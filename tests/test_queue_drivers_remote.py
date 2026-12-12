"""SQS and Beanstalkd specifics beyond the shared queue conformance suite."""
import json
import secrets

import pytest

from kitsune.queue.drivers import BeanstalkdDriver, Reserved, SqsDriver
from kitsune.support.aws import AwsClient, AwsError

HEADERS = {"Content-Type": "application/x-amz-json-1.0"}


async def create_queue(aws, name, **attributes):
    result = await AwsClient(aws, "sqs").request("POST", aws["endpoint"] + "/", headers={**HEADERS, "X-Amz-Target": "AmazonSQS.CreateQueue"},
                                                 body=json.dumps({"QueueName": name, "Attributes": attributes}).encode())
    return result.json()["QueueUrl"]


def payload(**extra):
    return {"id": secrets.token_hex(8), "job": "x:Y", "data": {}, "attempts": 0, **extra}


async def test_sqs_addressing_delays_and_visibility(aws):
    name = f"q{secrets.token_hex(4)}"
    url = await create_queue(aws, name)
    by_lookup = SqsDriver(aws, retry_after=30)
    by_prefix = SqsDriver({**aws, "prefix": url.rsplit("/", 1)[0] + "/"})
    by_url = SqsDriver(aws)
    first = payload()
    assert await by_lookup.push(name, first) == first["id"]
    assert await by_lookup.size(name) == 1 and await by_prefix.size(name) == 1 and await by_url.size(url) == 1
    reserved = await by_lookup.pop(name)
    assert reserved.payload["id"] == first["id"] and reserved.attempts == 1 and reserved.payload["attempts"] == 1
    assert await by_lookup.pop(name) is None                                                        # invisible while reserved
    await by_lookup.release(name, reserved, 0)
    again = await by_lookup.pop(name)
    assert again.attempts == 2
    await by_lookup.delete(name, again)
    assert await by_lookup.size(name) == 0
    await by_lookup.push(name, payload(), delay=60)
    assert await by_lookup.size(name) == 1 and await by_lookup.pop(name) is None
    with pytest.raises(ValueError, match="more than 900 seconds"):
        await by_lookup.push(name, payload(), delay=901)
    assert await by_lookup.clear(name) == 1
    await by_lookup.push(name, payload())
    assert await by_lookup.clear(name) == 1 and await by_lookup.size(name) == 0                    # a second purge inside the minute drains instead
    with pytest.raises(AwsError) as missing:
        await SqsDriver(aws).push("no-such-queue", payload())
    assert missing.value.status == 400
    queue_error = SqsDriver(aws)
    real_call = queue_error._call

    async def failing(action, body):
        if action == "PurgeQueue":
            raise AwsError(500, "InternalFailure", "x")
        return await real_call(action, body)

    queue_error._call = failing
    await queue_error.push(name, payload())
    with pytest.raises(AwsError):
        await queue_error.clear(name)


async def test_sqs_fifo_queues_get_group_and_deduplication_ids(aws):
    name = f"f{secrets.token_hex(4)}.fifo"
    await create_queue(aws, name, FifoQueue="true", ContentBasedDeduplication="false")
    driver = SqsDriver(aws)
    item = payload(group="tenant-1")
    await driver.push(name, item)
    await driver.push(name, item)                                                                  # same dedup id: accepted once
    await driver.push(name, payload())
    assert await driver.size(name) == 2
    first = await driver.pop(name)
    assert first.payload["id"] == item["id"]


async def test_sqs_release_clamps_the_visibility_timeout(aws):
    name = f"r{secrets.token_hex(4)}"
    await create_queue(aws, name)
    driver = SqsDriver(aws)
    await driver.push(name, payload())
    reserved = await driver.pop(name)
    await driver.release(name, reserved, -5)
    await driver.release(name, reserved, 10**9)


# ---- Beanstalkd -----------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
async def tube():
    driver = BeanstalkdDriver(port=51300, retry_after=30, timeout=5)
    name = f"t{secrets.token_hex(4)}"
    yield driver, name
    await driver.clear(name)
    await driver.close()


async def test_beanstalkd_lifecycle_counts_and_attempts(tube):
    driver, name = tube
    assert await driver.size(name) == 0                                                            # an unknown tube is empty, not an error
    item = payload()
    assert await driver.push(name, item) == item["id"]
    await driver.push(name, payload(), delay=30)
    assert await driver.size(name) == 2
    reserved = await driver.pop(name)
    assert reserved.payload["id"] == item["id"] and reserved.attempts == 1
    assert await driver.size(name) == 2 and await driver.pop(name) is None
    await driver.release(name, reserved, 0)
    again = await driver.pop(name)
    assert again.attempts == 2
    await driver.delete(name, again)
    assert await driver.size(name) == 1
    assert await driver.clear(name) == 1 and await driver.size(name) == 0


async def test_beanstalkd_switches_tubes_and_reconnects(tube):
    driver, name = tube
    other = name + "o"
    await driver.push(name, payload())
    await driver.push(other, payload())
    assert (await driver.pop(other)) is not None and (await driver.pop(name)) is not None
    driver._writer.close()                                                                         # the connection dies between calls
    await driver.push(name, payload())
    assert await driver.size(name) >= 1
    await driver.clear(other)
    await driver.clear(name)


async def test_beanstalkd_reports_protocol_failures(tube):
    driver, name = tube
    with pytest.raises(RuntimeError, match="refused the job"):
        await driver.push(name, payload(data="x" * 70000))                                         # beanstalkd's default job size limit is 65535 bytes
    broken = BeanstalkdDriver(port=1, timeout=1)
    with pytest.raises(OSError):
        await broken.size(name)
    await broken.close()
    dropped = BeanstalkdDriver(port=51300, timeout=5)
    await dropped.size(name)
    dropped._reader.readline = lambda: (_ for _ in ()).throw(ConnectionResetError("reset"))
    with pytest.raises(ConnectionResetError):
        await dropped.size(name)
    await dropped.close()
