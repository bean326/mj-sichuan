from collections import OrderedDict, deque
from threading import Lock
from time import monotonic


class RateLimit:
    def __init__(self, attempts, seconds, max_keys=4096):
        self.attempts = attempts
        self.seconds = seconds
        self.max_keys = max_keys
        self.buckets = OrderedDict()
        self.lock = Lock()

    def allow(self, key):
        with self.lock:
            now = monotonic()
            earliest = now - self.seconds
            while self.buckets and next(iter(self.buckets.values()))[-1] <= earliest:
                self.buckets.popitem(last=False)
            bucket = self.buckets.get(key)
            if bucket is None:
                if len(self.buckets) >= self.max_keys:
                    return False
                bucket = deque()
                self.buckets[key] = bucket
            while bucket and bucket[0] <= earliest:
                bucket.popleft()
            if len(bucket) >= self.attempts:
                return False
            bucket.append(now)
            self.buckets.move_to_end(key)
            return True
