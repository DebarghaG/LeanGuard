import LeanGuard.Temporal
import Lean.Data.Json

namespace LeanGuard
open Lean

structure Context where
  request : Event
  arguments : Json
  facts : Json
  history : History

/-- A named predicate on a context. Missing or ill-typed inputs return an error. -/
structure Check where
  name : String
  run : Context → Except String Bool

abbrev Policy := Rule Check

structure PolicyPack where
  name : String
  rules : List Policy
  schemas : List (String × Json) := []

namespace Data
def field (j : Json) (key : String) : Except String Json :=
  (j.getObjVal? key).mapError (fun e ↦ s!"{key}: {e}")

def str (j : Json) (key : String) : Except String String := do
  (← field j key).getStr?

def nat (j : Json) (key : String) : Except String Nat := do
  (← field j key).getNat?

def bool (j : Json) (key : String) : Except String Bool := do
  (← field j key).getBool?

def array (j : Json) (key : String) : Except String (Array Json) := do
  (← field j key).getArr?

def strings (j : Json) (key : String) : Except String (Array String) := do
  (← array j key).mapM Json.getStr?

def lookup (j : Json) (key : String) : Except String Json := field j key

def all (xs : Array Json) (p : Json → Except String Bool) : Except String Bool := do
  return (← xs.mapM p).all id

def any (xs : Array Json) (p : Json → Except String Bool) : Except String Bool := do
  return (← xs.mapM p).any id
end Data

def check (name : String) (run : Context → Except String Bool) : Formula Check :=
  .atom ⟨name, run⟩

def require (id : String) (actions : List String) (condition : Formula Check)
    (source : String) : Policy := ⟨id, .require, actions, condition, source⟩

def permit (id : String) (actions : List String) (condition : Formula Check := .top)
    (source : String := "native policy") : Policy := ⟨id, .permit, actions, condition, source⟩

def forbid (id : String) (actions : List String) (condition : Formula Check)
    (source : String) : Policy := ⟨id, .forbid, actions, condition, source⟩

def samePrincipal (a b : Event) : Bool := a.principal == b.principal
def sameConversation (a b : Event) : Bool := samePrincipal a b && a.session == b.session
def sameResource (a b : Event) : Bool := samePrincipal a b && a.resource == b.resource

def sameAuthority (a b : Event) : Bool := a.actor == b.actor && a.workflow == b.workflow &&
  a.delegation == b.delegation && a.peer == b.peer

def eventCheck (name : String) (p : Event → Event → Bool) : Formula Check :=
  check name fun c ↦ .ok (c.history.head?.any (p c.request))

def confirmedEvent : Formula Check := eventCheck "matching_confirmation" fun r e ↦
  sameConversation r e && sameAuthority r e && e.kind == "confirmed" && e.action == r.action &&
    e.resource == r.resource && e.binding == r.binding && r.binding != ""

def revokedEvent : Formula Check := eventCheck "matching_revocation" fun r e ↦
  sameConversation r e && e.kind == "revoked" && e.binding == r.binding

def usedConfirmation : Formula Check := eventCheck "confirmation_consumed" fun r e ↦
  sameConversation r e && e.kind == "dispatch" && e.binding == r.binding

/-- A matching confirmation happened earlier, hasn't been revoked, and hasn't been used by a dispatch. -/
def confirmed : Formula Check :=
  .within .conversation (.previous none ((.since none (.neg revokedEvent) confirmedEvent) ⋏
    .neg (.once none usedConfirmation)))

/-- `confirmed`, but the confirmation must be at most `seconds` old at decision time. -/
def confirmedWithin (seconds : Nat) : Formula Check :=
  confirmed ⋏ .within .conversation (.once (some seconds) confirmedEvent)

def observed (actions : List String) : Formula Check :=
  .within .conversation (.previous none (.once none
    (eventCheck "successful_resource_observation" fun r e ↦
    sameResource r e && sameConversation r e && r.workflow == e.workflow && e.kind == "success" &&
      actions.contains e.action)))

def neverDispatched (actions : List String) : Formula Check :=
  .neg (.once none (eventCheck "resource_dispatch" fun r e ↦
    sameResource r e && e.kind == "dispatch" && actions.contains e.action))

def countEvents (h : History) (p : Event → Bool) : Nat := (h.filter p).length
def sumEvents (h : History) (p : Event → Bool) : Nat :=
  (h.filter p).foldl (fun n e ↦ n + e.amount) 0

def quotaMatches (request : Event) (window : Nat) (e : Event) : Bool :=
  samePrincipal request e && e.kind == "dispatch" &&
    e.time ≤ request.time && request.time - e.time ≤ window

def quota (calls amount window : Nat) : Formula Check := check "dispatch_quota" fun c ↦
  let matching := quotaMatches c.request window
  .ok (countEvents c.history matching < calls &&
    sumEvents c.history matching + c.request.amount ≤ amount)

/-- An unknown outcome keeps its reservation. The settlement test is independent of
event order, including on imported histories. -/
def noUnresolvedDispatch (h : History) (inScope : Event → Bool) : Bool :=
  let settled := Std.HashSet.ofList ((h.filter fun e ↦
    ["success", "failure", "reconciled"].contains e.kind).map Event.id)
  !(h.any fun e ↦ inScope e && e.kind == "dispatch" && !settled.contains e.id)

theorem noUnresolvedDispatch_eq (h : History) (inScope : Event → Bool) :
    noUnresolvedDispatch h inScope = !(h.any fun e ↦ inScope e && e.kind == "dispatch" &&
      !(h.any fun outcome ↦ outcome.id == e.id &&
        ["success", "failure", "reconciled"].contains outcome.kind)) := by
  simp only [noUnresolvedDispatch, Std.HashSet.contains_ofList, List.contains_eq_any_beq,
    List.any_map, List.any_filter, Function.comp_def, BEq.comm, Bool.and_comm]

def singleFlight : Formula Check := check "single_inflight_call" fun c ↦
  .ok (noUnresolvedDispatch c.history fun e ↦
    sameConversation c.request e || sameResource c.request e)

structure Decision where
  allow : Bool
  reasons : List String
  errors : List String
  evidence : List String
  deriving ToJson, FromJson

def evaluationErrors (ctx : Context) : Formula Check → History → List String
  | .atom a, h => match a.run { ctx with history := h } with
    | .ok _ => []
    | .error e => [s!"{a.name}: {e}"]
  | .top, _ | .bot, _ => []
  | .neg p, h => evaluationErrors ctx p h
  | .conj p q, h | .disj p q, h => evaluationErrors ctx p h ++ evaluationErrors ctx q h
  | .previous w p, h =>
    if inWindow w h h.tail then evaluationErrors ctx p h.tail else []
  | .once w p, h =>
    let suffixes := h.tails.toArray
    (List.range h.length).flatMap fun i ↦
      if inWindow w h suffixes[i]! then evaluationErrors ctx p suffixes[i]! else []
  | .since w p q, h =>
    let suffixes := h.tails.toArray
    let witnesses := (List.range h.length).filter fun i ↦ inWindow w h suffixes[i]!
    -- Intervening positions need not be in the window. Collect their errors once
    -- up to the last possible witness, sharing the reversed prefixes.
    let last := witnesses.max?.getD 0
    let prefixes := ((List.range last).scanl (fun acc j ↦
      List.reverseAux (evaluationErrors ctx p suffixes[j]!) acc) []).toArray
    witnesses.flatMap fun i ↦ evaluationErrors ctx q suffixes[i]! ++ prefixes[i]!.reverse
  | .within scope p, h => evaluationErrors ctx p (projectAtHead scope h)

def validationErrors (pack : PolicyPack) (ctx : Context) : List String :=
  (pack.rules.filter (fun r ↦ r.applies ctx.request.action)).flatMap fun r ↦
    (evaluationErrors ctx r.condition ctx.history).map (fun e ↦ s!"{r.id}/{e}")

def atomValue (ctx : Context) (a : Check) (h : History) : Bool :=
  ((a.run { ctx with history := h }).toOption).getD false

/-- Share the Boolean results between admission, diagnostics and the audit report.
Error collection still visits both branches even when evaluation short-circuits. -/
def decideWithResults (pack : PolicyPack) (ctx : Context) : Decision × List (Policy × Bool) :=
  let results := (pack.rules.filter fun r ↦ r.applies ctx.request.action).map fun r ↦
    (r, evaluate (atomValue ctx) r.condition ctx.history)
  let hasPermit := results.any fun (r, value) ↦ r.effect == .permit && value
  let required := results.all fun (r, value) ↦ !(r.effect == .require) || value
  let prohibited := results.any fun (r, value) ↦ r.effect == .forbid && value
  let errors := validationErrors pack ctx
  let reasons := results.filterMap fun (r, value) ↦
    if (r.effect == .require && !value) || (r.effect == .forbid && value)
      then some r.id else none
  ({ allow := hasPermit && required && !prohibited && errors.isEmpty
     reasons := if hasPermit then reasons else "default_deny" :: reasons
     errors := errors
     evidence := ctx.history.map Event.id }, results)

def decidePolicy (pack : PolicyPack) (ctx : Context) : Decision :=
  (decideWithResults pack ctx).1

/-- Sharing rule results preserves every field, including the order of reasons and evidence. -/
theorem decidePolicy_eq (pack : PolicyPack) (ctx : Context) :
    decidePolicy pack ctx =
      let atom := atomValue ctx
      let errors := validationErrors pack ctx
      let reasons := (pack.rules.filter (fun r ↦ r.applies ctx.request.action)).filterMap fun r ↦
        let value := evaluate atom r.condition ctx.history
        if (r.effect == .require && !value) || (r.effect == .forbid && value)
          then some r.id else none
      { allow := authorize pack.rules atom ctx.request.action ctx.history && errors.isEmpty
        reasons := if permitted pack.rules atom ctx.request.action ctx.history then reasons
          else "default_deny" :: reasons
        errors := errors
        evidence := ctx.history.map Event.id } := by
  simp only [decidePolicy, decideWithResults, authorize, permitted, requirementsMet, forbidden,
    List.any_map, List.all_map, List.any_filter, List.all_filter, List.filterMap_map,
    Function.comp_def, Bool.not_and, Bool.or_assoc, Bool.and_assoc]

theorem decision_sound (pack : PolicyPack) (ctx : Context)
    (h : (decidePolicy pack ctx).allow = true) :
    authorize pack.rules (atomValue ctx) ctx.request.action ctx.history = true := by
  simp only [decidePolicy_eq, Bool.and_eq_true] at h
  exact h.1

theorem decision_no_errors (pack : PolicyPack) (ctx : Context)
    (h : (decidePolicy pack ctx).allow = true) : validationErrors pack ctx = [] := by
  simp only [decidePolicy_eq, Bool.and_eq_true] at h
  simpa using h.2

/-- The pack's meaning in LeanLTL, including the requirement that evaluation raise no errors. -/
def PolicyPack.toLeanLTL (pack : PolicyPack) (ctx : Context) : LeanLTL.TraceSet History :=
  (authorizationLeanLTL pack.rules (atomValue ctx) ctx.request.action).and
    (LeanLTL.TraceSet.const (validationErrors pack ctx = []))

def validatePack (pack : PolicyPack) : Except String Unit := do
  if pack.name.isEmpty then throw "empty policy pack name"
  let ids := pack.rules.map Rule.id
  if ids.eraseDups.length != ids.length then throw "duplicate policy id"
  if pack.rules.isEmpty then throw "empty policy pack"
  for r in pack.rules do
    if r.id.isEmpty || r.actions.isEmpty then throw "empty rule id or action scope"

end LeanGuard
