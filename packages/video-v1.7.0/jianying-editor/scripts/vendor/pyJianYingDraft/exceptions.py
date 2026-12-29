class TrackNotFound(NameError):
    pass
class AmbiguousTrack(ValueError):
    pass
class SegmentOverlap(ValueError):
    pass

class MaterialNotFound(NameError):
    pass
class AmbiguousMaterial(ValueError):
    pass

class ExtensionFailed(ValueError):
    pass

class DraftNotFound(NameError):
    pass
class AutomationError(Exception):
    pass
class ExportTimeout(Exception):
    pass
