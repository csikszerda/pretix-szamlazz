"""Types for what pretix adds at runtime, which a type checker can't see by itself."""

from django.http import HttpRequest
from pretix.base.models import Event, Organizer, User


class EventRequest(HttpRequest):
    """A backend request for an event: pretix's middleware sets the event and organizer, and the
    backend is only open to logged-in users. Only used for type annotations."""

    event: Event
    organizer: Organizer
    # Narrower than HttpRequest's, which allows anonymous users.
    user: User  # pyrefly: ignore[bad-override-mutable-attribute]
