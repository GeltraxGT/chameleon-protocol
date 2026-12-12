"""Chameleon Protocol: a connection that morphs its wire form."""
from .forms import Form, Message
from .observer import MorphPolicy, TrafficObserver
from .session import ChameleonSession

__all__ = ["Form", "Message", "ChameleonSession", "MorphPolicy",
           "TrafficObserver"]
