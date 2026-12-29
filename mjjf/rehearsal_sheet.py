import argparse
import json
from pathlib import Path

import cv2

from test_scanner import ScannerTests


def main():
    parser = argparse.ArgumentParser(description='生成可打印的川麻单打合成演练图（不是正式纸表）。')
    parser.add_argument('scenario', type=Path)
    parser.add_argument('destination', type=Path)
    arguments = parser.parse_args()
    rounds = json.loads(arguments.scenario.read_text(encoding='utf-8'))['sichuan_singles_v1']
    arguments.destination.mkdir(parents=True, exist_ok=True)
    fixture = ScannerTests()
    for round_number, tables in enumerate(rounds[:1], 1):
        for table_number, table in enumerate(tables, 1):
            scores = dict(zip(table['handNumbers'], table['hands'], strict=True))
            image = fixture.completed_sheet(scores, tilted=False)
            label = f'MJJF TEST SHEET ONLY  |  ROUND {round_number}  /  TABLE {table_number}'
            cv2.putText(image, label, (102, 53), cv2.FONT_HERSHEY_SIMPLEX, 0.9, 32, 2, cv2.LINE_AA)
            path = arguments.destination / f'R{round_number}-T{table_number}.png'
            path.write_bytes(cv2.imencode('.png', image)[1].tobytes())
            print(path)


if __name__ == '__main__':
    main()
