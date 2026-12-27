from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Path as PathParam
from fastapi import Query, Request
from fastapi.templating import Jinja2Templates
from starlette.responses import RedirectResponse, Response

from .models import User
from .security import csrf_token

templates = Jinja2Templates(directory=Path(__file__).with_name("templates"))
templates.env.globals["csrf_token"] = csrf_token
ID = Annotated[int, PathParam(gt=0, le=2**63 - 1)]
Page = Annotated[int, Query(ge=1, le=100000)]
Search = Annotated[str, Query(max_length=100)]
SIZE = 25


def render(
    request: Request, name: str, user: User | None = None, status: int = 200, **data: Any
) -> Response:
    def link(**params: Any) -> str:
        return "?" + urlencode({**request.query_params, **params})

    return templates.TemplateResponse(
        request, name + ".html", {"user": user, "link": link, **data}, status_code=status
    )


def redirect(path: str) -> RedirectResponse:
    # Routes supply only static paths and validated numeric IDs. Never consume Referer.
    return RedirectResponse(path, status_code=303)
