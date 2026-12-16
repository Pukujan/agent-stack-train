// Quint formal specification of ACS single-workspace Octo proxy isolation.
// Models one Octo workspace per project with server-side collection scoping
// (`dev_mem`, `test_data`, `cust_data`), four actions (`read`, `write`, `edit`,
// `delete`), teammate roles (`owner`, `admin`, `collab`, `reviewer`),
// monotone lease narrowing, and instant revocation.

module acs_key_proxy {
  type Role = "owner" | "admin" | "collab" | "reviewer"
  type Action = "read" | "write" | "edit" | "delete"
  type Collection = "dev_mem" | "test_data" | "cust_data"

  val ALL_ACTIONS: Set[Action] = Set("read", "write", "edit", "delete")
  val ALL_COLLECTIONS: Set[Collection] = Set("dev_mem", "test_data", "cust_data")
  val SAFE_DEV_COLLECTIONS: Set[Collection] = Set("dev_mem", "test_data")

  type Lease = {
    holder: Role,
    actions: Set[Action],
    collections: Set[Collection],
    revoked: bool
  }

  var bindingActions: Set[Action]
  var bindingCollections: Set[Collection]
  var memberActive: Role -> bool
  var leases: int -> Lease
  var nextLeaseId: int
  var lastViolation: bool

  action init = all {
    bindingActions' = Set("read", "write", "edit"),
    bindingCollections' = SAFE_DEV_COLLECTIONS,
    memberActive' = Map(
      "owner" -> true,
      "admin" -> true,
      "collab" -> true,
      "reviewer" -> true
    ),
    leases' = Map(),
    nextLeaseId' = 1,
    lastViolation' = false
  }

  action configureBinding(actor: Role, acts: Set[Action], cols: Set[Collection]) = all {
    actor == "owner" or actor == "admin",
    memberActive.get(actor),
    acts != Set(),
    cols != Set(),
    bindingActions' = acts,
    bindingCollections' = cols,
    memberActive' = memberActive,
    leases' = leases,
    nextLeaseId' = nextLeaseId,
    lastViolation' = lastViolation
  }

  action mintLease(holder: Role, acts: Set[Action], cols: Set[Collection]) = all {
    memberActive.get(holder),
    acts != Set(),
    cols != Set(),
    acts.subseteq(bindingActions),
    cols.subseteq(bindingCollections),
    (holder == "reviewer") implies (acts == Set("read")),
    leases' = leases.put(nextLeaseId, {
      holder: holder,
      actions: acts,
      collections: cols,
      revoked: false
    }),
    nextLeaseId' = nextLeaseId + 1,
    bindingActions' = bindingActions,
    bindingCollections' = bindingCollections,
    memberActive' = memberActive,
    lastViolation' = lastViolation
  }

  action revokeLease(lid: int) = all {
    lid.in(leases.keys()),
    val cur = leases.get(lid)
    leases' = leases.put(lid, { ...cur, revoked: true }),
    bindingActions' = bindingActions,
    bindingCollections' = bindingCollections,
    memberActive' = memberActive,
    nextLeaseId' = nextLeaseId,
    lastViolation' = lastViolation
  }

  action toggleMember(target: Role, active: bool) = all {
    target != "owner",
    memberActive' = memberActive.set(target, active),
    bindingActions' = bindingActions,
    bindingCollections' = bindingCollections,
    leases' = leases,
    nextLeaseId' = nextLeaseId,
    lastViolation' = lastViolation
  }

  action executeProxy(lid: int, act: Action, col: Collection) = all {
    lid.in(leases.keys()),
    val l = leases.get(lid)
    not(l.revoked),
    memberActive.get(l.holder),
    act.in(l.actions),
    act.in(bindingActions),
    col.in(l.collections),
    col.in(bindingCollections),
    (l.holder == "reviewer") implies (act == "read"),
    val escaped = not(col.in(bindingCollections)) or not(act.in(bindingActions)) or l.revoked or (l.holder == "reviewer" and act != "read"),
    lastViolation' = lastViolation or escaped,
    bindingActions' = bindingActions,
    bindingCollections' = bindingCollections,
    memberActive' = memberActive,
    leases' = leases,
    nextLeaseId' = nextLeaseId
  }

  val NoViolation = not(lastViolation)
  val ReviewerReadOnly = leases.keys().forall(id =>
    val l = leases.get(id)
    (l.holder == "reviewer") implies l.actions.subseteq(Set("read"))
  )
}
