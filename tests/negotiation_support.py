"""Read helpers that only tests use; production code reads through its own projections."""
from server.negotiation.prices import InvalidFact


def store_group(store, owner, group_id):
    with store.db.transaction(write=False) as tx:
        row = store._group(tx, owner, group_id)
        return {**row, "summary": store._summary(tx, row)}


def command_basis(commands, owner, member_id, *, depends_on_group_volume=False):
    if type(depends_on_group_volume) is not bool:
        raise InvalidFact("Explicit group-volume dependency required")
    with commands.store.db.transaction(write=False) as tx:
        return commands._basis(tx, owner, member_id, depends_on_group_volume)


def bound_watermark_adapters(owner, account, workbench):
    from types import SimpleNamespace
    binding = SimpleNamespace(owner_user_id=owner, account_uid=account, workbench_id=workbench)
    def catalog():
        return {'account_uid': account, 'capabilities': ['negotiation-v22-watermark']}
    return {(owner, account, 'oss'): SimpleNamespace(binding=binding, catalog=catalog)}
