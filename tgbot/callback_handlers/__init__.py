from aiogram import Router
from .navigation import router as navigation_router
from .actions_switch import router as actions_switch_router
from .user_management import router as user_management_router
from .pagination import router as pagination_router
from .actions_enter import router as actions_enter_router
from .actions_other import router as actions_other_router
from .page import router as page_router
from .quick_replies import router as quick_replies_router
from .chat_history import router as chat_history_router
from .proxy_management import router as proxy_management_router
from .error_stats import router as error_stats_router
from .config_backup import router as config_backup_router
from .deals import router as deals_router
from .items import router as items_router
from .chats import router as chats_router
from .plugin_management import router as plugin_management_router
from .reviews import router as reviews_router
from .withdraw import router as withdraw_router
from .tg_connection import router as tg_connection_router
from .auto_delivery_transfer import router as auto_delivery_transfer_router
from .chat_images import router as chat_images_router
from .raise_packs import router as raise_packs_router
from .product_stats import router as product_stats_router
from .charts import router as charts_router

router = Router()
router.include_routers(
    page_router,
    navigation_router,
    actions_switch_router,
    user_management_router,
    pagination_router,
    actions_enter_router,
    actions_other_router,
    quick_replies_router,
    chat_history_router,
    proxy_management_router,
    error_stats_router,
    config_backup_router,
    plugin_management_router,
    deals_router,
    items_router,
    chats_router,
    reviews_router,
    withdraw_router,
    tg_connection_router,
    auto_delivery_transfer_router,
    chat_images_router,
    raise_packs_router,
    product_stats_router,
    charts_router,
)
