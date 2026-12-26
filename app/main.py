from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from starlette.middleware.sessions import SessionMiddleware
from app import jobs
from app.core.config import settings
from app.db.session import AsyncSessionLocal, engine
from app.api.v1 import auth, artist_applications, admin, admin_images, catalogue, testimonials, exhibitions, me_artist_profile, studio, orders, webhooks, wishlist, notifications, questions, shipping_quotes
from app.admin_panel.auth import AdminAuthRequired
from app.admin_panel import login_routes
from app.admin_panel import application_routes
from app.admin_panel import artwork_routes
from app.admin_panel import artist_routes
from app.admin_panel import bulk_routes
from app.admin_panel import review_routes
from app.admin_panel import watermark_routes
from app.admin_panel import user_routes
from app.admin_panel import exhibition_routes
from app.admin_panel import order_routes
from app.admin_panel import question_routes
from app.admin_panel import notification_routes
from app.admin_panel import quote_routes
from app.admin_panel import verify_routes

@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = None
    if settings.SCHEDULER_ENABLED:
        task = jobs.start_scheduler(engine, AsyncSessionLocal)
    try:
        yield
    finally:
        if task is not None:
            await jobs.stop_scheduler(task)


app = FastAPI(
    lifespan=lifespan,
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_PREFIX}/openapi.json",
    docs_url=f"{settings.API_V1_PREFIX}/docs",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=['*'],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(
    SessionMiddleware,
    secret_key=settings.SECRET_KEY,
    session_cookie="admin_session",
    path="/admin",
    https_only=settings.cookie_secure,
)


@app.exception_handler(AdminAuthRequired)
async def admin_auth_required_handler(request, exc):
    return RedirectResponse(url="/admin/login", status_code=303)


app.include_router(auth.router, prefix=settings.API_V1_PREFIX + "/auth", tags=["Auth"])
app.include_router(
    artist_applications.router, prefix=settings.API_V1_PREFIX, tags=["Artist Application"]
)
app.include_router(me_artist_profile.router, prefix=settings.API_V1_PREFIX, tags=["Artist Profile"])
app.include_router(studio.router, prefix=settings.API_V1_PREFIX, tags=["Artist Studio"])
app.include_router(orders.router, prefix=settings.API_V1_PREFIX, tags=["Orders"])
app.include_router(wishlist.router, prefix=settings.API_V1_PREFIX, tags=["Wishlist"])
app.include_router(notifications.router, prefix=settings.API_V1_PREFIX, tags=["Notifications"])
app.include_router(questions.router, prefix=settings.API_V1_PREFIX, tags=["Questions"])
app.include_router(shipping_quotes.router, prefix=settings.API_V1_PREFIX, tags=["Shipping quotes"])
app.include_router(webhooks.router, prefix=settings.API_V1_PREFIX, tags=["Webhooks"])
app.include_router(admin.router, prefix=settings.API_V1_PREFIX, tags=["Admin"])
app.include_router(admin_images.router, prefix=settings.API_V1_PREFIX, tags=["Admin"])
app.include_router(catalogue.router, prefix=settings.API_V1_PREFIX, tags=["Catalogue"])
app.include_router(testimonials.router, prefix=settings.API_V1_PREFIX, tags=["Testimonials"])
app.include_router(exhibitions.router, prefix=settings.API_V1_PREFIX, tags=["Exhibitions"])
app.include_router(login_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False)
app.include_router(application_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(artwork_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
# artist_routes owns POST /users/{id}/reissue-password; register it before user_routes, whose
# generic POST /users/{id}/{action} would otherwise swallow it.
app.include_router(artist_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(review_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(watermark_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(bulk_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(user_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(exhibition_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(order_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(question_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(quote_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(verify_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])
app.include_router(notification_routes.router, prefix="/admin", tags=["Admin Panel"], include_in_schema=False, dependencies=[Depends(order_routes.load_nav_counts)])

@app.get("/health", tags=["Health"])
async def health_check():
    return {
        "status": "healthy",
        "environment": settings.ENVIRONMENT,
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)