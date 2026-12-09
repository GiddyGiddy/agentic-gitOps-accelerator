"""Read-only reports on routing quality, model commentary and risk calibration (`gitops-reports`)."""

import argparse
import json

from app.llm.advisory import shadow_report
from app.query_metrics import evaluate_questions, load_cases, query_report
from app.risk_calibration import calibration_report
from app.storage.db import create_database
from config.settings import get_settings

DATABASE_REPORTS = {"queries": query_report, "advisory": shadow_report, "calibration": calibration_report}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", choices=[*DATABASE_REPORTS, "evaluate"])
    name = parser.parse_args().report
    settings = get_settings()
    if name == "evaluate":
        # Calls the configured model with generic keywords and identifier kinds only; nothing is looked up.
        report = evaluate_questions(settings, load_cases())
    else:
        engine, factory = create_database(settings.database_url)
        try:
            with factory() as session:
                report = DATABASE_REPORTS[name](session)
        finally:
            engine.dispose()
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
