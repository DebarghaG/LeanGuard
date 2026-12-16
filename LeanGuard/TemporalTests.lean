import LeanGuard.Tests
import LeanGuard.PolicyProofs

/-! Regression tests written as LeanLTL satisfaction statements and checked with `decide`. -/

namespace LeanGuard.TemporalTests
open Tests

theorem empty_previous :
    ¬ (historyTrace [] ⊨ (Formula.previous none (.top : Formula String)).toLeanLTL atom) := by
  decide

theorem empty_once :
    ¬ (historyTrace [] ⊨ (Formula.once none (.top : Formula String)).toLeanLTL atom) := by
  decide

theorem empty_since :
    ¬ (historyTrace [] ⊨ (Formula.since none .top (.top : Formula String)).toLeanLTL atom) := by
  decide

theorem empty_negation :
    historyTrace [] ⊨ (Formula.neg (.bot : Formula String)).toLeanLTL atom := by
  decide

theorem singleton_strong_previous :
    ¬ (historyTrace [event "now" 100] ⊨
      (Formula.previous none (Formula.neg (.atom "absent"))).toLeanLTL atom) := by
  decide

theorem inclusive_window :
    historyTrace trace ⊨ (Formula.once (some 10) (.atom "approval")).toLeanLTL atom := by
  decide

theorem expired_window :
    ¬ (historyTrace trace ⊨ (Formula.once (some 10) (.atom "old")).toLeanLTL atom) := by
  decide

theorem unbounded_excludes_future :
    ¬ (historyTrace [event "now" 90, event "future" 100] ⊨
      (Formula.once none (.atom "future")).toLeanLTL atom) := by
  decide

theorem zero_window_equal_times :
    historyTrace [event "now" 100, event "approval" 100] ⊨
      (Formula.previous (some 0) (.atom "approval")).toLeanLTL atom := by
  decide

theorem since_immediate_witness :
    historyTrace [event "approval" 100] ⊨
      (Formula.since none .bot (.atom "approval")).toLeanLTL atom := by
  decide

theorem since_excludes_witness_from_left :
    historyTrace trace ⊨
      (Formula.since none (.neg (.atom "approval")) (.atom "approval")).toLeanLTL atom := by
  decide

theorem since_checks_intervening_positions :
    ¬ (historyTrace [event "now" 100, event "revoked" 95, event "approval" 90] ⊨
      (Formula.since none (.neg (.atom "revoked")) (.atom "approval")).toLeanLTL atom) := by
  decide

theorem nested_window_origin :
    historyTrace [event "now" 100, event "previous" 90, event "old" 80] ⊨
      (Formula.previous none (.once (some 10) (.atom "old"))).toLeanLTL atom := by
  decide

theorem scope_before_previous :
    historyTrace [event "now" 100, { event "foreign" 95 with session := "other" },
      event "approval" 90] ⊨
      (Formula.within .conversation (.previous none (.atom "approval"))).toLeanLTL atom := by
  decide

theorem suffix_sensitive_atom :
    historyTrace trace ⊨ (Formula.once none (.atom ())).toLeanLTL
      (fun _ h ↦ h.length == 2) := by
  decide

theorem bounded_confirmation :
    historyTrace (timedApproval 3600).history ⊨
      (confirmedWithin 3600).toLeanLTL (atomValue (timedApproval 3600)) := by
  decide

theorem expiry_uses_decision_clock :
    ¬ (historyTrace shiftedApproval.history ⊨
      (confirmedWithin 3600).toLeanLTL (atomValue shiftedApproval)) := by
  decide

theorem errors_prevent_leanLTL_admission :
    ¬ (historyTrace errorContext.history ⊨ errorPack.toLeanLTL errorContext) := by
  intro accepted
  have allowed := (decision_leanLTL_correct errorPack errorContext).mpr accepted
  have denied : (decidePolicy errorPack errorContext).allow = false := by decide
  rw [denied] at allowed
  contradiction

def errorAt (id : String) : Formula Check := check "position_error" fun c ↦
  if c.history.head?.any (fun e ↦ e.id == id) then .error "malformed observation" else .ok true

theorem expired_once_error_ignored :
    evaluationErrors errorContext (.once (some 10) (errorAt "old")) trace = [] := by decide

theorem boundary_once_error_retained :
    (evaluationErrors errorContext (.once (some 10) (errorAt "approval")) trace).isEmpty = false := by
  decide

theorem expired_previous_error_ignored :
    evaluationErrors errorContext (.previous (some 9) failing) trace = [] := by decide

theorem empty_previous_error_ignored :
    evaluationErrors errorContext (.previous none failing) [] = [] := by decide

theorem expired_since_error_ignored :
    evaluationErrors errorContext (.since (some 10) (errorAt "old") (errorAt "old")) trace = [] := by
  decide

theorem since_intervening_error_retained :
    (evaluationErrors errorContext (.since (some 10) (errorAt "now") .top) trace).isEmpty = false := by
  decide

theorem nested_error_window_uses_local_origin :
    (evaluationErrors errorContext (.previous none (.once (some 10) (errorAt "old"))) trace).isEmpty = false := by
  decide

theorem future_error_ignored :
    evaluationErrors errorContext (.once none (errorAt "future"))
      [event "now" 90, event "future" 100] = [] := by decide

private def namedError (name : String) : Formula Check := check name fun c ↦
  .error (c.history.head?.map Event.id |>.getD "empty")

theorem once_error_order_and_duplicates :
    evaluationErrors errorContext (.once (some 10) (namedError "at"))
      [event "now" 100, event "same" 92, event "same" 90, event "expired" 89] =
        ["at: now", "at: same", "at: same"] := by decide

theorem since_error_order_and_duplicates :
    evaluationErrors errorContext (.since none (namedError "left") (namedError "right"))
      trace = ["right: now", "right: approval", "left: now", "right: old", "left: now",
        "left: approval"] := by decide

theorem since_nonmonotone_window_preserves_intervening_errors :
    evaluationErrors errorContext
      (.since (some 10) (.conj (namedError "a") (namedError "b")) (namedError "witness"))
      [event "now" 100, event "future" 110, event "boundary" 90, event "expired" 89] =
        ["witness: now", "witness: boundary", "a: now", "b: now", "a: future",
         "b: future"] := by decide

theorem nested_since_error_window_origin :
    evaluationErrors errorContext
      (.previous none (.since (some 10) (namedError "left") (namedError "right")))
      [event "now" 100, event "previous" 90, event "boundary" 80, event "expired" 79] =
        ["right: previous", "right: boundary", "left: previous"] := by decide

end LeanGuard.TemporalTests
