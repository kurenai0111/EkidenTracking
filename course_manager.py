#!/usr/bin/python3
"""
Course Manager Module
駅伝コースの管理を行うモジュール
"""
import os
import json
from typing import Optional, List, Dict

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
COURSE_FILE_PATHS = [
    os.path.join(SCRIPT_DIR, "course.json"),  # ローカル（優先）
    "/opt/ekiden/course.json",  # システム
]


class CourseManager:
    """駅伝コースを管理するクラス"""

    def __init__(self):
        self.active_course: Optional[Dict] = None
        self.load_course()

    def load_course(self) -> bool:
        """コースデータをファイルから読み込む"""
        for path in COURSE_FILE_PATHS:
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)

                if "points" in data and isinstance(data["points"], list):
                    self.active_course = data
                    print(f"[COURSE] Loaded {len(data['points'])} course points from {path}")
                    return True
                else:
                    print(f"[COURSE] Invalid course data format in {path}")
                    continue

            except Exception as e:
                print(f"[COURSE] Error loading course from {path}: {e}")
                continue

        print(f"[COURSE] No course file found")
        self.active_course = None
        return False

    def get_course_points(self) -> List[tuple]:
        """コースポイントのリストを取得"""
        if not self.active_course:
            return []

        return [
            (float(p['lat']), float(p['lon']))
            for p in self.active_course.get('points', [])
        ]

    def is_active(self) -> bool:
        """コースがアクティブかどうか"""
        return self.active_course is not None


# シングルトンインスタンス
course_manager = CourseManager()
