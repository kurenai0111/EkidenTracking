#!/usr/bin/python3
"""
GPS Corrector Module
GPSデータの補正を行うモジュール
"""
import math
from dataclasses import dataclass
from typing import Optional, Tuple, Dict, List
from collections import deque


@dataclass
class GPSPoint:
    """GPS座標を表すデータクラス"""
    lat: float
    lon: float
    timestamp: int  # epoch milliseconds
    accuracy: Optional[float] = None
    speed: Optional[float] = None


class GPSCorrector:
    """
    GPS位置の補正を行うクラス

    機能:
    - 異常値検出（速度ベース）
    - コーススナップ
    - 速度計算
    """

    # 定数
    EARTH_RADIUS_KM = 6371.0
    MAX_SPEED_KMH = 50.0  # 最大許容速度 (km/h) - 駅伝ランナー想定
    MIN_SPEED_KMH = 0.5   # 最小移動検出速度 (km/h)
    SNAP_DISTANCE_M = 30.0  # コースへのスナップ距離 (m)
    SPRINT_SPEED_KMH = 25.0  # スプリント検出閾値 (km/h)

    def __init__(self, max_history: int = 10):
        """
        Args:
            max_history: 各デバイスの履歴保持数
        """
        self.max_history = max_history
        self.device_history: Dict[str, deque] = {}
        self.course_points: List[Tuple[float, float]] = []

    def correct_position(
        self, imei: str, point: GPSPoint
    ) -> Tuple[Optional[GPSPoint], str, str, dict]:
        """
        GPS位置を補正する

        Args:
            imei: デバイスIMEI
            point: 入力GPSポイント

        Returns:
            Tuple of:
                - 補正後のGPSPoint (Noneの場合はデータロス)
                - 補正タイプ ("none", "snap", "interpolate", "reject")
                - 補正理由の説明
                - 速度情報 dict
        """
        # デバイス履歴を取得または初期化
        if imei not in self.device_history:
            self.device_history[imei] = deque(maxlen=self.max_history)

        history = self.device_history[imei]

        # 速度情報の計算
        speed_info = self._calculate_speed_info(history, point)

        # 異常値チェック
        if speed_info["instant_speed"] > self.MAX_SPEED_KMH:
            reason = f"Speed {speed_info['instant_speed']:.1f}km/h exceeds max {self.MAX_SPEED_KMH}km/h"
            return None, "reject", reason, speed_info

        # コーススナップ（コースが設定されている場合）
        corrected_point = point
        correction_type = "none"
        correction_reason = "No correction needed"

        if self.course_points:
            snapped, snap_distance = self._snap_to_course(point)
            if snapped and snap_distance <= self.SNAP_DISTANCE_M:
                corrected_point = snapped
                correction_type = "snap"
                correction_reason = f"Snapped to course (distance: {snap_distance:.1f}m)"

        # 履歴に追加
        history.append(corrected_point)

        return corrected_point, correction_type, correction_reason, speed_info

    def _calculate_speed_info(self, history: deque, current: GPSPoint) -> dict:
        """速度情報を計算"""
        result = {
            "instant_speed": 0.0,
            "smoothed_speed": 0.0,
            "is_sprint": False,
            "acceleration": 0.0,
        }

        if not history:
            return result

        # 直前のポイントとの速度
        last = history[-1]
        distance_km = self.calculate_distance(
            last.lat, last.lon, current.lat, current.lon
        ) / 1000.0

        time_diff_h = (current.timestamp - last.timestamp) / (1000 * 3600)  # ms to hours

        if time_diff_h > 0:
            result["instant_speed"] = distance_km / time_diff_h

        # 平滑化速度（過去数ポイントの平均）
        if len(history) >= 2:
            speeds = []
            for i in range(1, min(5, len(history))):
                p1 = history[-i-1] if i+1 <= len(history) else history[0]
                p2 = history[-i]
                d = self.calculate_distance(p1.lat, p1.lon, p2.lat, p2.lon) / 1000.0
                t = (p2.timestamp - p1.timestamp) / (1000 * 3600)
                if t > 0:
                    speeds.append(d / t)
            if speeds:
                result["smoothed_speed"] = sum(speeds) / len(speeds)

        # スプリント検出
        result["is_sprint"] = result["instant_speed"] > self.SPRINT_SPEED_KMH

        # 加速度計算（簡易版）
        if len(history) >= 2 and time_diff_h > 0:
            prev_speed = 0
            if len(history) >= 2:
                p1 = history[-2]
                p2 = history[-1]
                d = self.calculate_distance(p1.lat, p1.lon, p2.lat, p2.lon) / 1000.0
                t = (p2.timestamp - p1.timestamp) / (1000 * 3600)
                if t > 0:
                    prev_speed = d / t
            result["acceleration"] = (result["instant_speed"] - prev_speed) / (time_diff_h * 3600)  # km/h/s

        return result

    def _snap_to_course(self, point: GPSPoint) -> Tuple[Optional[GPSPoint], float]:
        """
        最も近いコースポイントにスナップする

        Returns:
            Tuple of (スナップ後のGPSPoint, 距離(m))
        """
        if not self.course_points:
            return None, float('inf')

        min_distance = float('inf')
        closest_point = None

        for lat, lon in self.course_points:
            distance = self.calculate_distance(point.lat, point.lon, lat, lon)
            if distance < min_distance:
                min_distance = distance
                closest_point = (lat, lon)

        if closest_point:
            snapped = GPSPoint(
                lat=closest_point[0],
                lon=closest_point[1],
                timestamp=point.timestamp,
                accuracy=point.accuracy,
                speed=point.speed
            )
            return snapped, min_distance

        return None, float('inf')

    @staticmethod
    def calculate_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
        """
        2点間の距離をメートルで計算（Haversine formula）

        Args:
            lat1, lon1: 点1の緯度経度
            lat2, lon2: 点2の緯度経度

        Returns:
            距離（メートル）
        """
        R = 6371000  # 地球の半径（メートル）

        lat1_rad = math.radians(lat1)
        lat2_rad = math.radians(lat2)
        delta_lat = math.radians(lat2 - lat1)
        delta_lon = math.radians(lon2 - lon1)

        a = (math.sin(delta_lat / 2) ** 2 +
             math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2)
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

        return R * c
