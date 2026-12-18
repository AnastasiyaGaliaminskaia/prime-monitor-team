from prime.data import get_daily_revenue_cached


if __name__ == "__main__":
    test_date = "2026-08-03"

    print("Первый запуск (запрос в базу, если кэш пуст):")
    print(get_daily_revenue_cached(test_date))

    print("\nВторой запуск (должен прочитать из кэша):")
    print(get_daily_revenue_cached(test_date))
