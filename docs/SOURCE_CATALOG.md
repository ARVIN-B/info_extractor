# منابع فعال

برای هر جست‌وجو سه MCP نقشه/فروشگاه و یک مسیر مستقل وب با هم اجرا می‌شوند.

| منبع | ابزار/مسیر | شیوهٔ جست‌وجو و شماره |
|---|---|---|
| نشان | `ns_search` سپس `ns_place` | شمارهٔ خروجی جست‌وجو و جزئیات مکان؛ schema فعلی فیلتر تلفن ندارد و شناسهٔ واقعی نتیجه برای جزئیات استفاده می‌شود. |
| بلد | `bl_nearby`/`bl_search` و در صورت نیاز `bl_place` | `bl_nearby` schema فعلی `with_phone` دارد و با مقدار `true` فراخوانی می‌شود؛ تلفن نتیجه/جزئیات هم استخراج می‌شود. |
| ایمالز | `em_shops` و در صورت نبود موبایل `em_shop` | جست‌وجوی مستقیم فروشگاه، تماس‌های موجود را از همان پاسخ استخراج می‌کند و برای پروفایل فاقد موبایل جزئیات می‌گیرد. |
| وب | Remote Business Discovery با SSE (پیش‌فرض)؛ در حالت خاموش SearXNG → Firecrawl `/v2/crawl` | رویدادهای سایت تدریجی دریافت و موبایل معتبر همان لحظه ذخیره می‌شود؛ نتیجهٔ نهایی reconcile و بر اساس شماره deduplicate می‌شود. مسیر محلی با `BUSINESS_DISCOVERY_ENABLED=False` فعال می‌شود و دو provider هم‌زمان اجرا نمی‌شوند. |

شمارهٔ خروجی به شکل `09XXXXXXXXX` canonical می‌شود. قید یکتایی `(search_job, normalized_number)` منبع برنده را نگه می‌دارد و duplicate بین laneها را حذف می‌کند. آدرس فقط وقتی یکی از مسیرها منتشر کند در خروجی می‌آید.

هر lane رکورد `SourceExecution` مستقل و خطای مستقل دارد. محدودیت rate upstream با cooldown و حفظ نتایج قبلی مدیریت می‌شود؛ retry بی‌نهایت یا proxy rotation انجام نمی‌شود. نام منابع غیرفعال، connectorها و بسته‌هایشان از runtime و `requirements.txt` حذف شده‌اند.
# Update 8 recovery and target behavior

`JobContact` holds only canonical unique mobile numbers up to the requested target. When a source receives a temporary limit, it persists the exact checkpoint and cooldown, then waits independently. Celery beat periodically requeues jobs whose cooldown has expired; completed lanes remain completed. Permanent authentication, schema, or configuration failures do not retry indefinitely.

Business Discovery API v3 streams saved numbers through `number_found`, which Info stores immediately before committing the SSE cursor. `url_completed` is used for aggregate reconciliation without an approval decision. Target completion and cancellation use the remote stop endpoint. See [BUSINESS_DISCOVERY.md](BUSINESS_DISCOVERY.md) for configuration and recovery details.
