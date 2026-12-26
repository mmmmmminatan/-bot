"""Mbot Web roulette backend module.

This file is intentionally separate from main.py. Existing roulette routes remain
untouched; call register_roulette_routes(app, deps) only when migrating the route
registration in a controlled change.
"""
from __future__ import annotations

import secrets
from flask import jsonify, request, session

ROULETTE_WHEEL_ORDER = [
    0, 32, 15, 19, 4, 21, 2, 25, 17, 34, 6, 27, 13, 36, 11, 30, 8,
    23, 10, 5, 24, 16, 33, 1, 20, 14, 31, 9, 22, 18, 29, 7, 28, 12,
    35, 3, 26,
]
ROULETTE_WEB_RED = {
    1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36
}
VALID_BET_TYPES = {
    "number", "split", "corner", "red", "black", "odd", "even", "low",
    "high", "dozen1", "dozen2", "dozen3", "column1", "column2", "column3",
}


def _position(number: int):
    return None if number == 0 else ((number - 1) // 3, 2 - ((number - 1) % 3))


def validate_bets(raw_bets):
    """Validate and normalize client bets. Raises ValueError for invalid input."""
    if not isinstance(raw_bets, list) or not raw_bets or len(raw_bets) > 100:
        raise ValueError("invalid_bets")

    bets = []
    total_stake = 0
    for item in raw_bets:
        if not isinstance(item, dict):
            raise ValueError("invalid_bets")
        kind = str(item.get("type", ""))
        raw_value = item.get("value", 0)
        amount = int(item.get("amount", 0))
        if kind not in VALID_BET_TYPES or not 1 <= amount <= 1_000_000:
            raise ValueError("invalid_bets")

        if kind == "number":
            value = int(raw_value)
            if not 0 <= value <= 36:
                raise ValueError("invalid_bets")
        elif kind in ("split", "corner"):
            nums = sorted(int(part) for part in str(raw_value).split(","))
            expected = 2 if kind == "split" else 4
            if len(nums) != expected or len(set(nums)) != expected:
                raise ValueError("invalid_bets")
            if any(number < 0 or number > 36 for number in nums):
                raise ValueError("invalid_bets")
            if kind == "split":
                if 0 in nums:
                    valid = next(number for number in nums if number != 0) in (1, 2, 3)
                else:
                    c1, r1 = _position(nums[0])
                    c2, r2 = _position(nums[1])
                    valid = ((r1 == r2 and abs(c1 - c2) == 1)
                             or (c1 == c2 and abs(r1 - r2) == 1))
            else:
                if 0 in nums:
                    valid = False
                else:
                    positions = [_position(number) for number in nums]
                    columns = sorted({position[0] for position in positions})
                    rows = sorted({position[1] for position in positions})
                    valid = (
                        len(columns) == 2 and len(rows) == 2
                        and set(positions) == {
                            (column, row) for column in columns for row in rows
                        }
                    )
            if not valid:
                raise ValueError("invalid_bets")
            value = ",".join(str(number) for number in nums)
        else:
            value = 0

        total_stake += amount
        bets.append({"type": kind, "value": value, "amount": amount})

    if not 1 <= total_stake <= 1_000_000:
        raise ValueError("stake_range")
    return bets, total_stake


def calculate_payout(bets, landed):
    """Return (payout, winning_bets, color) for a validated physical wheel result."""
    landed = int(landed)
    if landed not in ROULETTE_WHEEL_ORDER:
        raise ValueError("invalid_result")
    color = "green" if landed == 0 else (
        "red" if landed in ROULETTE_WEB_RED else "black"
    )
    payout = 0
    winning = []
    for bet in bets:
        kind, value, amount = bet["type"], bet["value"], int(bet["amount"])
        won, multiplier = False, 0
        if kind == "number":
            won, multiplier = landed == value, 36
        elif kind == "split":
            won, multiplier = landed in [int(number) for number in value.split(",")], 18
        elif kind == "corner":
            won, multiplier = landed in [int(number) for number in value.split(",")], 9
        elif kind == "red":
            won, multiplier = color == "red", 2
        elif kind == "black":
            won, multiplier = color == "black", 2
        elif kind == "odd":
            won, multiplier = landed != 0 and landed % 2 == 1, 2
        elif kind == "even":
            won, multiplier = landed != 0 and landed % 2 == 0, 2
        elif kind == "low":
            won, multiplier = 1 <= landed <= 18, 2
        elif kind == "high":
            won, multiplier = 19 <= landed <= 36, 2
        elif kind.startswith("dozen"):
            group = int(kind[-1])
            won, multiplier = (group - 1) * 12 < landed <= group * 12, 3
        elif kind.startswith("column"):
            column = int(kind[-1])
            won, multiplier = landed != 0 and (landed - 1) % 3 == column - 1, 3

        returned = amount * multiplier if won else 0
        payout += returned
        if won:
            winning.append({
                "type": kind, "value": value, "amount": amount,
                "payout": returned,
            })
    return payout, winning, color


def register_roulette_routes(app, deps):
    """Register the API route using dependencies supplied by the host application.

    Required deps keys:
      connect, database_url, web_vip_adjust_settlement, web_score_get,
      web_score_set, record_coin, schedule_web_coin_log
    """
    required = {
        "connect", "database_url", "web_vip_adjust_settlement",
        "web_score_get", "web_score_set", "record_coin",
        "schedule_web_coin_log",
    }
    missing = required.difference(deps)
    if missing:
        raise ValueError("Missing roulette dependencies: " + ", ".join(sorted(missing)))

    @app.post("/api/roulette/spin")
    def web_roulette_spin():
        user = session.get("user")
        if not user or not user.get("id"):
            return jsonify({"error": "login_required", "message": "Discord連携が必要です。"}), 401

        csrf = session.get("web_csrf_token")
        supplied_csrf = request.headers.get("X-CSRF-Token", "")
        if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
            return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403

        payload = request.get_json(silent=True) or {}
        currency = str(payload.get("currency", "$")).upper()
        if currency not in ("$", "OWO"):
            return jsonify({"error": "invalid_currency"}), 400

        try:
            bets, total_stake = validate_bets(payload.get("bets"))
        except (TypeError, ValueError, OverflowError) as exc:
            code = str(exc) or "invalid_bets"
            if code == "stake_range":
                return jsonify({"error": code, "message": "合計投入額は1〜1,000,000 scoreにしてね。"}), 400
            return jsonify({"error": "invalid_bets", "message": "賭け内容を確認してね。"}), 400

        try:
            landed = int(payload.get("landed_number"))
            payout, winning, color = calculate_payout(bets, landed)
        except (TypeError, ValueError, OverflowError):
            return jsonify({"error": "invalid_result", "message": "抽選結果が不正です。"}), 400

        payout, vip_cashback, is_vip = deps["web_vip_adjust_settlement"](
            str(user["id"]), total_stake, payout
        )
        try:
            with deps["connect"](deps["database_url"], connect_timeout=8) as connection:
                with connection.cursor() as cursor:
                    before = deps["web_score_get"](cursor, str(user["id"]), currency)
                    if before < total_stake:
                        return jsonify({
                            "error": "insufficient_score",
                            "balance": before,
                            "required": total_stake,
                            "message": "残高が足りないよ。必要額は"
                                       + currency + format(total_stake, ",") + "。",
                        }), 400
                    after = before - total_stake + payout + vip_cashback
                    deps["web_score_set"](cursor, str(user["id"]), after, currency)
        except Exception:
            app.logger.exception("Roulette score settlement failed")
            return jsonify({"error": "database_error", "message": "スコアの更新に失敗したよ。"}), 503

        deps["record_coin"]({
            "type": "web_roulette", "user_id": str(user["id"]),
            "bets": bets, "number": landed, "color": color,
            "stake": total_stake, "payout": payout,
            "vip_cashback": vip_cashback, "is_vip": is_vip,
            "before": before, "after": after,
            "net_change": after - before, "source": "web",
        })
        deps["schedule_web_coin_log"](
            {**user, "currency": currency}, "ルーレット", "プレイ精算",
            after - before, before, after,
            f"出目: {landed} ({color}) / 投入: {total_stake:,} score / "
            f"払い戻し: {payout:,} score / VIP還元: {vip_cashback:,} score / "
            f"純増減: {after - before:+,} score / 賭け数: {len(bets)}",
            payout=int(payout),
        )
        return jsonify({
            "ok": True, "number": landed, "color": color,
            "total_stake": total_stake, "total_payout": payout,
            "net_change": after - before, "balance": after,
            "currency": currency, "winning_bets": winning,
        })
