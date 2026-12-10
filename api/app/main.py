from app.asaas.webhook_routes import router as asaas_webhook_router
from app.billing.routes import router as billing_router
from app.asaas.routes import router as asaas_router
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware


from app.admin.routes import router as admin_router
from app.store_admin.routes import router as hardt_store_admin_router
from app.core.config import settings
from app.central_bms.queue import lifespan as central_bms_lifespan
from app.central_bms.routes import router as central_bms_router
from app.central_bms.webhooks import router as central_bms_webhooks
from app.argos.admin_routes import router as argos_admin_router
from app.argos.domain_only_routes import router as argos_domain_only_router
from app.argos.fleet_analytics import admin_router as argos_fleet_admin_router
from app.argos.fleet_analytics import worker_router as argos_fleet_worker_router
from app.argos.worker_routes import router as argos_worker_router
from app.argos.control_admin_routes import (
    router as argos_control_admin_router,
)
from app.argos.control_worker_routes import (
    router as argos_control_worker_router,
)
from app.argos.company_intake_worker_routes import (
    router as argos_company_intake_worker_router,
)
from app.auth.routes import router as auth_router
from app.finance.routes import router as finance_router
from app.licenses.routes import router as licenses_router
from app.products.routes import router as products_router
from app.users.routes import router as users_router
from app.client.routes import router as client_router
from app.wallet.routes import router as wallet_router
from app.inventory.routes import router as store_router
from app.smm.routes import router as smm_router
from app.sms.routes import router as sms_router


app = FastAPI(
    lifespan=central_bms_lifespan,
    title="Hardt Systems API",
    version="1.0.0",
)

app.include_router(
    asaas_router,
    prefix="/api/v1",
)



app.include_router(
    billing_router,
    prefix="/api/v1",
)



app.include_router(
    asaas_webhook_router,
    prefix="/api/v1",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def root():
    return {
        "message": "Hardt Systems API",
        "status": "online",
        "docs": "/docs",
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
    }


app.include_router(
    auth_router,
    prefix="/api/v1",
)

app.include_router(
    users_router,
    prefix="/api/v1",
)

app.include_router(hardt_store_admin_router, prefix="/api/v1")

app.include_router(
    admin_router,
    prefix="/api/v1",
)

app.include_router(argos_domain_only_router, prefix="/api/v1")
app.include_router(argos_fleet_admin_router, prefix="/api/v1")
app.include_router(argos_fleet_worker_router, prefix="/api/v1")
app.include_router(central_bms_router, prefix="/api/v1")
app.include_router(central_bms_webhooks)

app.include_router(
    argos_admin_router,
    prefix="/api/v1",
)

app.include_router(
    argos_worker_router,
    prefix="/api/v1",
)

app.include_router(
    argos_control_admin_router,
    prefix="/api/v1",
)

app.include_router(
    argos_control_worker_router,
    prefix="/api/v1",
)

app.include_router(
    argos_company_intake_worker_router,
    prefix="/api/v1",
)

app.include_router(
    products_router,
    prefix="/api/v1",
)

app.include_router(
    licenses_router,
    prefix="/api/v1",
)

app.include_router(
    finance_router,
    prefix="/api/v1",
)

app.include_router(
    client_router,
    prefix="/api/v1",
)

app.include_router(
    wallet_router,
    prefix="/api/v1",
)

app.include_router(
    store_router,
    prefix="/api/v1",
)


app.include_router(
    smm_router,
    prefix="/api/v1",
)


app.include_router(
    sms_router,
    prefix="/api/v1",
)
