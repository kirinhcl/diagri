from growbridge.ports import RawSample


class ListSource:
    """A SampleSource over a fixed list, like a legacy store that keeps its own cursor."""

    def __init__(self, samples):
        self.samples = list(samples)

    def read_after(self, cursor, limit):
        return [s for s in self.samples if s.cursor > cursor][:limit]


def raw(cursor, at, device="d", experiment="exp-1", stage="veg"):
    owner = {"device_id": device, "experiment_id": experiment, "stage_id": stage}
    return RawSample(cursor=cursor, received_at=at, captured_at=at, data={"t": 1.0}, **owner)
