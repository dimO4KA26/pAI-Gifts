# PR 4: ограниченная on-chain история

> Исторический дизайн. По `4.txt` оконный/ascending HTTP и его timeout-ограничение
> заменены: [descending + watermark](2027-01-01-toncenter-desc-design.md).
> Остальные ограничения точного NFT/расходов/opt-in сохранены.

## Intent and scope

Дополнительное наблюдение завершённых покупок, не история всех маркетов и не
обещание перепродажи. Продолжение согласованного `/workspace/plan.md`, PR 4;
владелец попросил создавать PR без промежуточных согласований обычного кода.
PR #18 слит, база `dc237e4`. Mini App, сделки и кошельки не затрагиваются.

## Approaches

1. Полная история всех NFT, сопоставление названий/атрибутов: слишком большой
   охват для E2.1.Micro, ложные совпадения. Не выбираем.
2. Запрос по NFT при каждом просмотре: простой, но умножает запросы, не даёт
   постоянного курсора и устойчивого наблюдения. Не выбираем.
3. Ограниченный общий feed + точный адрес NFT + SQLite: выбор автора, ранее
   описан пользователю и принят запросом «создавай pr4». Цена: большинство
   off-chain подарков/продаж останется вне охвата, история одного NFT редка.

## Source evidence (2027-01-01)

- https://toncenter.com/api/v3/doc.json — публичная схема TON Index 1.2.6.
- https://docs.ton.org/api/v3/actions-and-traces/get-actions — actions,
  cursor с теми же фильтрами/sort, без offset; time filters по trace_end_utime.
- https://docs.ton.org/api/rate-limit — без API key 1 запрос/сек.
- Публичный GET `/api/v3/actions?action_type=nft_purchase&limit=3&sort=desc`
  ответил 200 без ключа. Две записи с метаданными gift NFT, одна TON DNS;
  marketplace у всех null. Это выборка, не реестр поддерживаемых рынков.
- Индексатор toncenter/ton-indexer, `indexer/indexer/events/blocks/nft.py`
  и `ton-index-go/index/parse/actions.go` различает transfer/purchase; price
  переносится из sale full_price. Payout не объявляем чистым доходом/комиссией.

## Contracts and data

`CompletedSale`: source, trace_id, action_id, nft_address (canonical raw),
collection_address optional, price_nano int, occurred_at int Unix UTC,
marketplace optional. Без владельцев, адресов кошельков и сырых payload.
`SalesPage`: sales tuple, next_cursor optional, action_count int.
`SalesSource.fetch_sales(*, start_utime, end_utime, cursor=None, limit=100,
wait_until_ready=True)`; collector передаёт False, соблюдая deadline без ожидания.
Общий адресный helper проверяет raw и friendly TON с CRC16; это проверка
формата, не обращение к кошелькам. Нет совпадений по именам или метаданным.

Парсер принимает только nft_purchase, success is True, finality finalized,
details.is_purchase is True, положительную целую цену TON, валидный NFT,
trace/action ID и trace_end_utime. Transfer/failed/pending отбрасываются;
испорченная purchase/page вызывает SourceParseError, курсор не двигается.
Явно неподдерживаемая валюта пропускается как action, но не становится TON и
не блокирует весь feed. Отсутствие валюты принимается по текущему TON-specific
классификатору sale contracts/TON auction bids; это ограничение версии источника,
а не универсальное правило NFT. Новые jetton/payment_asset поля исключаются.
Маркет не угадывается.

## Bounded collection

`TONCENTER_ENABLED=0` по умолчанию. При 1 и активном автоцикле — не больше
одной страницы (100 actions) после уведомлений за цикл, без нового worker.
Первый проход: последние 24 часа до now-300s, фиксированное окно максимум
3600s, sort asc. Курсор и его исходные time filters сохраняются вместе.
Пока есть next_cursor, временные границы не меняются, даже после рестарта.
Продвигающийся курсор сохраняется даже на пустой странице. Без курсора
страница завершает окно, если меньше limit;
полная без курсора считается ошибкой, чтобы не пропускать незагруженные записи.
Следующее окно начинается с предыдущего end (граница включительно).
Догнав now-300s, повторяем последние 600s: дедуп по source/trace/action.
Не гарантируем полноту TON Center или индексацию с задержкой больше overlap.

Сохранение страницы, курсора и очистка — одна SQLite-транзакция.
Retention 30 суток и максимум 10000 последних записей, число/даты относятся
только к сохранённой выборке. Ошибка не двигает курсор; повтор безопасен.
HTTP старты сериализованы, минимум 1s, timeout 15s; без немедленных retry:
сеть/5xx повторяются следующим циклом, 429/503 сохраняют Retry-After (число
или HTTP-date) для следующего вызова. Фоновый collector использует атомарный
non-waiting режим: SourceNotReady откладывает GET, не ждёт Retry-After внутри
worker и не выдаёт фиктивную успешную страницу. Блокирующие callers сохраняют
прерываемое общим stop event ожидание.

## Analysis and display

`/sales <адрес NFT>` только владельцу: локальная выборка за последние 30 суток,
точное совпадение NFT, число, первая/последняя дата UTC, min/median наблюдавшихся
цен и источник. При отсутствии — «нет данных», не «продаж не было».
В тексте всегда охват/retention/статус сбора/последняя ошибка и неизвестные
комиссии. `/help` поясняет, что /deal и /scan пока остаются объявлениями.
Никаких запросов TON Center из ручной команды, никаких URL из метаданных.

Чистый результат допустим в чистом анализаторе только при >=3 недавних
наблюдениях точного NFT, положительной цене входа и явно подтверждённых
целых расходах продавца и покупателя с источником. Расходы привязаны отдельно
к каждому source/trace/action, адресу NFT, цене/времени продажи и цене входа;
это replay наблюдавшихся сделок с фактическими расходами, не перенос комиссии
другого рынка на будущую продажу. None не равно нулю;
нулевые расходы требуют такого же evidence. Formula: observed sale price
minus seller fee minus entry price minus buyer/network/transfer costs.
Публичный feed не подтверждает все расходы, поэтому /sales net не выводит.
Три наблюдения — ограничитель автора, не статистическая гарантия.

## Non-goals and risks

Без новых зависимостей, платных API, ключей, MTProto, реальных сделок,
отслеживания людей, правок AGENTS.md/ARCHITECTURE.md, Mini App и PR 5.
Без доказательств по атрибутам не объединяем разные NFT. Не утверждаем,
что все nft_purchase — Telegram gifts: общий feed содержит другие NFT.
Live нагрузка Oracle, полнота индекса и Windows runtime не проверены.
