from kitsune.facades import Route

from app.http.controllers.post_controller import PostController

Route.api_resource("posts", PostController)


@Route.get("/ping")
async def ping():
    return {"pong": True}


async def me(request):
    return await request.user("api")


Route.get("/me", me).middleware("auth:api")
