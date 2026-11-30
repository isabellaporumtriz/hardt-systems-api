from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import decode_access_token
from app.users.models import User
from app.users.repositories import get_user_by_id


bearer_scheme = HTTPBearer()

_ARGOS_OPERATOR_ENDPOINTS = {
    "app.auth.routes": {"read_current_user"},
    "app.client.routes": {"update_client_password"},
    "app.argos.domain_only_routes": {
        "get_inventory", "companies", "lookup_company", "preview_cnpj",
        "history", "reserve", "publish", "revalidate",
    },
    "app.argos.fleet_analytics": {"start_audit", "list_audits", "read_audit", "worker_status"},
}


def require_operator_endpoint(user: User, endpoint) -> None:
    if user.is_admin or not user.can_operate_argos_domains:
        return
    allowed = _ARGOS_OPERATOR_ENDPOINTS.get(getattr(endpoint, "__module__", ""), set())
    if getattr(endpoint, "__name__", "") not in allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Acesso restrito às operações autorizadas do Argos.")



def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Token inválido ou expirado.",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        payload = decode_access_token(credentials.credentials)
        user_id = payload.get("sub")

        if not user_id:
            raise credentials_exception

        user_uuid = UUID(user_id)

    except (jwt.InvalidTokenError, ValueError):
        raise credentials_exception

    user = get_user_by_id(db, user_uuid)

    if not user or not user.is_active:
        raise credentials_exception

    require_operator_endpoint(user, request.scope.get("endpoint"))
    return user


def get_current_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acesso restrito a administradores.",
        )

    return current_user


def get_current_argos_domain_operator(
    current_user: User = Depends(get_current_user),
) -> User:
    if not (current_user.is_admin or getattr(current_user, "can_operate_argos_domains", False)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acesso restrito aos operadores de Domínios & LPs.",
        )
    return current_user


def get_current_client(
    current_user: User = Depends(get_current_user),
) -> User:
    if current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acesso restrito a clientes.",
        )

    return current_user