"""Errors of the service layer, in the same shape as the engines' (kyc.core.errors)."""

from __future__ import annotations

from kyc.core.errors import KycError


class Unauthorized(KycError):
    code = "unauthorized"
    http_status = 401


class PayloadTooLarge(KycError):
    code = "payload_too_large"
    http_status = 413


class SelfieTokenInvalid(KycError):
    code = "selfie_token_invalid"
    http_status = 422


class ChallengeTokenInvalid(KycError):
    code = "challenge_token_invalid"
    http_status = 422


class VideoUnreadable(KycError):
    code = "video_unreadable"
    http_status = 422


class VideoTooLong(KycError):
    code = "video_too_long"
    http_status = 422


class LiveSessionNotFound(KycError):
    code = "session_not_found"
    http_status = 404
