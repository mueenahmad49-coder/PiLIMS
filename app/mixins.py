from app.activity import set_current_user


class TrackUserMixin:
    """
    Explicitly sets the current user for activity logging.

    Not required anymore: ActivityMiddleware + DRF already expose the token
    user to signals. Kept for backward compatibility.
    """

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.user and request.user.is_authenticated:
            set_current_user(request.user)


ActivityUserMixin = TrackUserMixin
