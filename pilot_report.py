"""
Отчёт по пилоту (S1-18): метрики из refit.db за последние N дней в Markdown.

Запуск (на сервере или локально рядом с refit.db):
    python pilot_report.py              # за 7 дней → pilot_report.md
    python pilot_report.py --days 14 --out report.md

Цифры — те же, что в /stats, но за период пилота. Выводы для спринта 2 команда
дописывает в раздел «Выводы» сама: скрипт подсказывает только пороги из плана.
"""
import argparse
from datetime import date

import stats


def pct(part: int, whole: int) -> str:
    return f"{round(100 * part / whole)}%" if whole else "—"


def build_report(days: int) -> str:
    s = stats.collect_stats(days)
    fb = s["feedback"]
    fb_total = sum(fb.values())
    lines = [
        f"# Пилот ReConsultant — отчёт за {days} дн. (по {date.today():%d.%m.%Y})",
        "",
        "## Пользователи",
        "",
        "| Метрика | Значение |",
        "| --- | --- |",
        f"| Всего пользователей | {s['users_total']} |",
        f"| Новых за период | {s['users_new']} |",
        f"| Заполнили профиль | {s['users_profile']} ({pct(s['users_profile'], s['users_total'])}) |",
        f"| Уведомления включены | {s['users_notify_on']} |",
        f"| Активных за период (было хоть одно действие) | {s['active_users']} |",
        "",
        "## Каталог и распознавание",
        "",
        "| Метрика | Значение |",
        "| --- | --- |",
        f"| Товаров в каталоге сейчас | {s['posts_available']} |",
        f"| Новых постов за период | {s['posts_new']} |",
        f"| Бренд распознан | {s['posts_brand']} ({pct(s['posts_brand'], s['posts_available'])}) |",
        f"| Размер есть (бирка или замеры) | {s['posts_size_any']} ({pct(s['posts_size_any'], s['posts_available'])}) |",
        f"| Участвуют в рассылке | {s['posts_structured']} ({pct(s['posts_structured'], s['posts_available'])}) |",
        "",
        "| Канал | В продаже | С брендом | В рассылке |",
        "| --- | --- | --- | --- |",
    ]
    for ch in s["channels"]:
        name = f"@{ch['username']}" + ("" if ch["is_active"] else " (выключен)")
        lines.append(f"| {name} | {ch['available'] or 0} | {ch['with_brand'] or 0} | {ch['structured'] or 0} |")
    lines += [
        "",
        "## Уведомления и переходы",
        "",
        "| Метрика | Значение |",
        "| --- | --- |",
        f"| Уведомлений отправлено | {s['notified_total']} |",
        f"| Получали уведомления | {s['notified_users']} чел. |",
        f"| Переходов к продавцу из уведомлений | {s['notify_clicked']} ({pct(s['notify_clicked'], s['notified_total'])}) |",
        f"| Карточек показано в каталоге и избранном | {s['card_views']} |",
        f"| Переходов к продавцу из каталога и избранного | {s['catalog_clicked']} ({pct(s['catalog_clicked'], s['card_views'])}) |",
        f"| Добавлений в избранное | {s['events'].get('fav_add', 0)} |",
        "",
        "## Обратная связь по посадке",
        "",
        f"Отзывов: {fb_total}. Подошло — {fb.get('fits', 0)}, мало — {fb.get('small', 0)}, "
        f"велико — {fb.get('big', 0)}.",
        "",
        "Популярные бренды в каталоге: " + (", ".join(f"{b} ({n})" for b, n in s["top_brands"]) or "—") + ".",
        "В избранном чаще всего: " + (", ".join(f"{b} ({n})" for b, n in s["fav_brands"]) or "—") + ".",
        "",
        "## Выводы для спринта 2",
        "",
        "Пороги из плана спринтов: если интерес к уведомлениям слабый — сдвигаем приоритет на поиск и каталог.",
        "",
        f"- Конверсия «уведомление → переход»: {pct(s['notify_clicked'], s['notified_total'])}.",
        f"- Доля «мало/велико» среди отзывов: {pct(fb.get('small', 0) + fb.get('big', 0), fb_total)} "
        "— если высокая, правим прибавки EASE в sizing.py.",
        f"- Доля постов в рассылке: {pct(s['posts_structured'], s['posts_available'])} "
        "— если низкая, расширяем словарь брендов и разбор замеров.",
        "- (вывод команды)",
        "",
    ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Отчёт по пилоту ReConsultant")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--out", default="pilot_report.md")
    args = parser.parse_args()
    report = build_report(args.days)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(report)
    print(f"Отчёт сохранён в {args.out}")


if __name__ == "__main__":
    main()
