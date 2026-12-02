"""Wires settings, database, I-STEM client, gateway and services together."""
from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from .config import Settings
from .db import make_engine, make_session_factory
from .gateways import build_gateway
from .gateways.base import GatewayAdapter
from .istem_client import IstemClient
from .mapping import ModeMapper
from .outbox import CallbackDispatcher
from .service import PaymentService


@dataclass
class Container:
    settings: Settings
    session_factory: object
    istem: IstemClient
    gateway: GatewayAdapter
    service: PaymentService
    dispatcher: CallbackDispatcher


def build_container(settings: Settings | None = None, *, istem_http: httpx.Client | None = None,
                    gateway: GatewayAdapter | None = None) -> Container:
    settings = settings or Settings()
    logging.basicConfig(level=settings.log_level,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Request URLs are logged by httpx at INFO; keep them out of routine logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    session_factory = make_session_factory(make_engine(settings.database_url))
    istem = IstemClient(settings, istem_http)
    gateway = gateway or build_gateway(settings)
    mapper = ModeMapper(settings.app_env, settings.mode_mapping_file)
    service = PaymentService(settings, session_factory, istem, gateway, mapper)
    dispatcher = CallbackDispatcher(settings, session_factory, istem)
    return Container(settings, session_factory, istem, gateway, service, dispatcher)
