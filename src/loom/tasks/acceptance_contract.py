"""Host method capability checks, independent of business success definitions."""


class InvalidAcceptanceContract(ValueError):
    code = 'ACCEPTANCE_DEFINITION'

    def __init__(self, message, criterion_id=None):
        self.criterion_id = criterion_id
        super().__init__(message)


def evidence_tool_ids(assembly):
    return [name for name, binding in assembly.bindings.items() if binding.placement != 'control']


def require_evidence_tool(assembly, name, identifier):
    if name not in evidence_tool_ids(assembly):
        raise InvalidAcceptanceContract(f'Method {identifier}: control transitions cannot supply execution evidence', identifier)
