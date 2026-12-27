from backend.tms_client import TMSClient


def main():
    tms = TMSClient()

    try:
        print("Connecting to Dellivery TMS...")

        result = tms.get_ndr_page(page=1)

        print("\nConnection successful!")

        if isinstance(result, dict):
            print("Response keys:", list(result.keys()))

            for key, value in result.items():
                if isinstance(value, list):
                    print(f"{key}: {len(value)} records")

                    if value and isinstance(value[0], dict):
                        print("Record fields:", list(value[0].keys()))

                elif key == "next_page":
                    print("Next page:", value)

        elif isinstance(result, list):
            print("Records received:", len(result))

            if result and isinstance(result[0], dict):
                print("Record fields:", list(result[0].keys()))

    except Exception as error:
        print("TMS connection failed:", str(error))

    finally:
        tms.close()


if __name__ == "__main__":
    main()