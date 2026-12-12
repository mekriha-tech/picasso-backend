from pathlib import Path
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from app.admin_panel.csrf import csrf_field

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["csrf_field"] = csrf_field


def orders_link(request) -> Markup:
    """The nav's Orders link with a count of orders needing the owner's attention (set per request
    by order_routes.load_nav_counts; no badge when unknown or zero)."""
    count = getattr(request.state, "orders_attention", None)
    badge = Markup(' <span class="badge">{}</span>').format(count) if count else Markup("")
    return Markup('<a href="/admin/orders">Orders{}</a>').format(badge)


templates.env.globals["orders_link"] = orders_link


def questions_link(request) -> Markup:
    """The nav's Questions link with the count of open questions (same rules as orders_link)."""
    count = getattr(request.state, "questions_open", None)
    badge = Markup(' <span class="badge">{}</span>').format(count) if count else Markup("")
    return Markup('<a href="/admin/questions">Questions{}</a>').format(badge)


templates.env.globals["questions_link"] = questions_link
