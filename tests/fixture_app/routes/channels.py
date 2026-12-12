from kitsune.facades import Broadcast

Broadcast.channel("private-orders.{order_id}", lambda user, order_id: str(user.id) == order_id)
Broadcast.channel("presence-room.{room}", lambda user, room: {"id": user.id, "info": {"name": user.name}})
