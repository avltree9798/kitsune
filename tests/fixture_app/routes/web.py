from kitsune.facades import Auth, Route
from kitsune.helpers import redirect, view
from kitsune.http import Request


@Route.get("/")
async def welcome():
    return view("welcome", {"name": "Kitsune"})


async def login_form():
    return view("login")


async def login(request: Request):
    data = await request.validate({"email": "required|email", "password": "required", "remember": "nullable"})
    if await Auth.attempt({"email": data["email"], "password": data["password"]}, remember=bool(data.get("remember"))):
        return redirect("/dashboard")
    return redirect("/login").with_errors({"email": ["These credentials do not match our records."]}).with_input()


async def dashboard(request: Request):
    user = await request.user()
    return f"Hello {user.name}"


async def logout(request: Request):
    await Auth.logout()
    request.session.invalidate()
    return redirect("/")


Route.get("/login", login_form).name("login").middleware("guest")
Route.post("/login", login).middleware("guest")
Route.get("/dashboard", dashboard).middleware("auth").name("dashboard")
Route.post("/logout", logout).name("logout")
Route.get("/users/{user}/posts/{post?}", lambda user, post=None: {"user": user, "post": post}).where_number("user").name("user.posts")


async def lang_probe(request: Request):
    from kitsune.helpers import trans, trans_choice
    from kitsune.facades import Lang

    return {"locale": Lang.locale(), "welcome": trans("Welcome"), "apples": trans_choice("messages.apples", 3), "only_en": trans("messages.only_en")}


Route.get("/lang", lang_probe).middleware("web", "locale")


# ---- authentication extras used by the tests -------------------------------------------------------------------------------------------
from kitsune.facades import Hash, Password


async def forgot_password(request: Request):
    data = await request.validate({"email": "required|email"})
    status = await Password.send_reset_link(data)
    return {"status": status}, 200 if status == "passwords.sent" else 422


async def reset_password(request: Request):
    data = await request.validate({"token": "required", "email": "required|email", "password": "required|min:8|confirmed"})

    async def apply(user, password):
        user.password = Hash.make(password)
        await user.save()

    status = await Password.reset({**data, "password": data["password"]}, apply)
    return {"status": status}, 200 if status == "passwords.reset" else 422


Route.get("/reset-password/{token}", lambda token: {"token": token}).name("password.reset")
Route.post("/forgot-password", forgot_password)
Route.post("/reset-password", reset_password)
Route.get("/verified-only", lambda: {"ok": True}).middleware("auth", "verified")
Route.get("/sensitive", lambda: {"ok": True}).middleware("auth", "password.confirm")
Route.get("/confirm-password", lambda: "type your password").middleware("auth").name("password.confirm")


async def confirm_password(request: Request):
    ok = await Auth.confirm_password(request.input("password", ""))
    return ({"confirmed": ok}, 200 if ok else 422)


Route.post("/confirm-password", confirm_password).middleware("auth")
Route.get("/basic", lambda request: request.user()).middleware("auth.basic")
Route.get("/guarded", lambda: {"ok": True}).middleware("auth", "auth.session")


async def logout_others(request: Request):
    return {"done": await Auth.logout_other_devices(request.input("password", ""))}


Route.post("/logout-others", logout_others).middleware("auth", "auth.session")
Auth.verification_routes()
