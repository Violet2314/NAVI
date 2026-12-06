"""Read-only feedback evidence report; never collapse non-response into rejection."""

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path


def summarize(database: Path) -> dict:
    # mode=ro fails on a missing database rather than accidentally creating one.
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute('SELECT trigger_type,seen_at,status,feedback,feedback_source FROM proactive_events').fetchall()
    groups = defaultdict(Counter)
    total = Counter()
    for row in rows:
        values = {'created': 1}
        if row['seen_at']:
            values['display_acknowledged'] = 1
        if row['status'] in {'pending', 'expired', 'cancelled'}:
            values[row['status']] = 1
        elif row['feedback_source'] == 'quiet':
            values['quiet_request'] = 1
        elif row['feedback_source'] == 'timeout':
            values['visible_non_response'] = 1
        elif row['feedback_source'] == 'text':
            values[f"matched_text_{row['feedback']}"] = 1
        elif row['feedback_source'] == 'explicit':
            values[f"explicit_{row['feedback']}"] = 1
        groups[row['trigger_type']].update(values)
        total.update(values)
    return {'events': dict(total), 'by_trigger': {key: dict(value) for key, value in sorted(groups.items())},
            'interpretation': 'Display acknowledgement is a visibility proxy, not proof of reading. '
                              'Non-response and expiry are not explicit rejection. Counts do not demonstrate policy effectiveness.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path, help='Path to NAVI app.db; opened read-only')
    args = parser.parse_args()
    print(json.dumps(summarize(args.database), ensure_ascii=False, indent=2))
