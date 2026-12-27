from backend.database import check_database


def main():
    try:
        result = check_database()

        if result == 1:
            print("Neon PostgreSQL connection successful!")

    except Exception:
        print("Database connection failed.")
        print("Check your local .env configuration.")
        raise


if __name__ == "__main__":
    main()