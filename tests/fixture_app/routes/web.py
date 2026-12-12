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
