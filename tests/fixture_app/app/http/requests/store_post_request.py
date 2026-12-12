from kitsune.validation import FormRequest


class StorePostRequest(FormRequest):
    def rules(self):
        return {"title": "required|string|min:3|max:100", "body": "nullable|string", "published": "boolean"}
