from railway_sdk import define_railway, github, project, service, volume


@define_railway
def main(ctx=None):
    # Keep doctor_state.json between runs
    data = volume("data", region="europe-west4-drams3a", sizeMB=5000)

    scraper = service(
        "scraper",
        source=github("matteocontrini/asuit-mmg", branch="main"),
        start="python main.py",
        deploy={
            # Run every hour (UTC)
            "cronSchedule": "0 * * * *",
            # Don't retry a failed run, so that a failure after posting doesn't post the same changes twice
            "restartPolicyType": "NEVER",
            # Limit each run to 1 vCPU and 512 MB. A run peaks at about 90 MB
            "limitOverride": {
                "containers": {
                    "cpu": 1,
                    "memoryBytes": 512 * 1024 * 1024,
                },
            },
        },
        volumeMounts={"/data": data},
        env={
            "SEARCH_MODE": "ambito",
            "AMBITO_NAME": "TN - SANITARIO CENTRO SUD 2",
            "DATA_DIR": "/data",
        },
    )

    return project(
        "asuit-mmg",
        # Leave the Telegram credentials to the dashboard, so that they stay out of the repository
        variables={"ignore": ["BOT_TOKEN", "CHANNEL_ID"]},
        resources=[scraper, data],
    )
