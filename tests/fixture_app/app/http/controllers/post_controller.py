from kitsune.http import Request, response
from kitsune.http.controller import Controller

from app.http.requests.store_post_request import StorePostRequest
from app.models.post import Post


class PostController(Controller):
    def __init__(self):
        super().__init__()
        self.middleware("auth:api", except_=["index", "show"])

    async def index(self, request: Request):
        return await Post.published().order_by("id").get()

    async def store(self, form: StorePostRequest, request: Request):
        user = await request.user("api")
        return response.json(await Post.create({**form.validated(), "user_id": user.id}), 201)

    async def show(self, post: Post):
        return post

    async def update(self, post: Post, form: StorePostRequest):
        await self.authorise("update", post)
        post.fill(form.validated())
        await post.save()
        return post

    async def destroy(self, post: Post):
        await self.authorise("delete", post)
        await post.delete()
        return response.no_content()
