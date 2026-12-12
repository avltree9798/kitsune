class PostPolicy:
    def update(self, user, post) -> bool:
        return user is not None and user.id == post.user_id

    def delete(self, user, post) -> bool:
        return user is not None and user.id == post.user_id
