class JyError(Exception):
    pass


class UserInputError(JyError):
    pass


class InfraError(JyError):
    pass


class DataError(JyError):
    pass
