"""Templates used by the ``make:*`` commands. ``{{ Name }}`` style placeholders."""

MODEL = '''from __future__ import annotations

from datetime import datetime
from typing import Optional

from kitsune.database import Model


class {{ Class }}(Model):
    __table__ = "{{ table }}"
    __fillable__: list[str] = []

    id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
'''

CONTROLLER_PLAIN = '''from __future__ import annotations

from kitsune.http import Request
from kitsune.http.controller import Controller


class {{ Class }}(Controller):
    pass
'''

CONTROLLER_INVOKABLE = '''from __future__ import annotations

from kitsune.http import Request
from kitsune.http.controller import Controller


class {{ Class }}(Controller):
    async def __call__(self, request: Request):
        return {}
'''

CONTROLLER_RESOURCE = '''from __future__ import annotations

from kitsune.http import Request, response
from kitsune.http.controller import Controller
{{ model_import }}

class {{ Class }}(Controller):
    async def index(self, request: Request):
        return {{ index_body }}

    async def create(self, request: Request):
        return {}
{{ store_sig }}
    async def show(self, {{ param }}{{ param_type }}):
        return {{ param }}

    async def edit(self, {{ param }}{{ param_type }}):
        return {{ param }}

    async def update(self, request: Request, {{ param }}{{ param_type }}):
        {{ param }}.fill(request.all())
        await {{ param }}.save()
        return {{ param }}

    async def destroy(self, {{ param }}{{ param_type }}):
        await {{ param }}.delete()
        return response.no_content()
'''

CONTROLLER_API = CONTROLLER_RESOURCE.replace('''    async def create(self, request: Request):
        return {}
''', "").replace('''    async def edit(self, {{ param }}{{ param_type }}):
        return {{ param }}

''', "")

REQUEST = '''from __future__ import annotations

from kitsune.validation import FormRequest


class {{ Class }}(FormRequest):
    def authorise(self) -> bool:
        return True

    def rules(self) -> dict:
        return {
            # "name": "required|string|max:255",
        }
'''

MIDDLEWARE = '''from __future__ import annotations


class {{ Class }}:
    async def handle(self, request, next, *params):
        return await next(request)
'''

PROVIDER = '''from __future__ import annotations

from kitsune.foundation import ServiceProvider


class {{ Class }}(ServiceProvider):
    def register(self) -> None:
        pass

    def boot(self) -> None:
        pass
'''

SEEDER = '''from __future__ import annotations

from kitsune.database import Seeder


class {{ Class }}(Seeder):
    async def run(self) -> None:
        pass
'''

FACTORY = '''from __future__ import annotations

from typing import Any

from kitsune.database import Factory

{{ model_import }}

class {{ Class }}(Factory["{{ Model }}"]):
    model = {{ Model }}

    def definition(self) -> dict[str, Any]:
        return {
            # "name": self.faker.name(),
        }
'''

COMMAND = '''from __future__ import annotations

from kitsune.console import Command


class {{ Class }}(Command):
    signature = "{{ command }}"
    description = "Describe the command"

    async def handle(self) -> int:
        self.info("It works!")
        return 0
'''

POLICY = '''from __future__ import annotations


class {{ Class }}:
    def view_any(self, user) -> bool:
        return True

    def view(self, user, model) -> bool:
        return True

    def create(self, user) -> bool:
        return user is not None

    def update(self, user, model) -> bool:
        return user is not None and user.id == getattr(model, "user_id", None)

    def delete(self, user, model) -> bool:
        return user is not None and user.id == getattr(model, "user_id", None)
'''

RESOURCE = '''from __future__ import annotations

from kitsune.http.resources import JsonResource


class {{ Class }}(JsonResource):
    def to_dict(self, request) -> dict:
        return self.resource.to_dict()
'''

EVENT = '''from __future__ import annotations


class {{ Class }}:
    def __init__(self, payload=None) -> None:
        self.payload = payload
'''

LISTENER = '''from __future__ import annotations


class {{ Class }}:
    async def handle(self, event) -> None:
        pass
'''

TEST = '''from __future__ import annotations


async def test_{{ snake }}(client):
    response = await client.get("/")
    response.assert_ok()
'''

JOB = '''from __future__ import annotations

from kitsune.queue import Job


class {{ Class }}(Job):
    tries = 3
    backoff = [10, 60]

    def __init__(self) -> None:
        pass

    async def handle(self) -> None:
        pass
'''

MAIL = '''from __future__ import annotations

from kitsune.mail import Content, Envelope, Mailable


class {{ Class }}(Mailable):
    def envelope(self) -> Envelope:
        return Envelope(subject="{{ Class }}")

    def content(self) -> Content:
        return Content(view="mail.{{ snake }}")
'''

NOTIFICATION = '''from __future__ import annotations

from kitsune.notifications import MailMessage, Notification


class {{ Class }}(Notification):
    def via(self, notifiable) -> list[str]:
        return ["mail", "database"]

    def to_mail(self, notifiable) -> MailMessage:
        return MailMessage().subject("{{ Class }}").line("The introduction to the notification.").action("Notification Action", "https://example.com")

    def to_array(self, notifiable) -> dict:
        return {}
'''

RULE = '''from __future__ import annotations


class {{ Class }}:
    """Use it in a rule list: ``{"field": ["required", {{ Class }}()]}``."""

    def validate(self, attribute, value, fail, validator=None) -> None:
        if not value:
            fail("The :attribute is invalid.")
'''

OBSERVER = '''from __future__ import annotations

from pyloquent import ModelObserver


class {{ Class }}(ModelObserver):
    async def created(self, model) -> None:
        pass

    async def updated(self, model) -> None:
        pass

    async def deleted(self, model) -> None:
        pass

# Register it in a service provider's boot(): MyModel.observe({{ Class }}())
'''

SCOPE = '''from __future__ import annotations


class {{ Class }}:
    """A global scope: ``MyModel.add_global_scope("{{ snake }}", {{ Class }}())``."""

    def __call__(self, query):
        return query
'''

EXCEPTION = '''from __future__ import annotations

from kitsune.http import HttpException


class {{ Class }}(HttpException):
    def __init__(self, message: str = "{{ Class }}") -> None:
        super().__init__(500, message)
'''

CHANNEL = '''from __future__ import annotations

from kitsune.facades import Broadcast


@Broadcast.channel("private-{{ snake }}.{id}")
def authorise(user, id) -> bool:
    return str(user.id) == str(id)
'''

VIEW = '''{% extends "layouts/app.html" %}
{% block content %}
  <h1>{{ Class }}</h1>
{% endblock %}
'''


def render(stub: str, **values: str) -> str:
    for k, v in values.items():
        stub = stub.replace("{{ " + k + " }}", v)
    return stub
