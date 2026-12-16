import LeanGuard.Policy
import LeanGuard.TemporalProofs

namespace LeanGuard

/-- When a formula evaluates without errors, specified separately from the evaluator. Both
sides of every connective are checked, but only at positions the operator reaches. For
`since`, that is the witness and every position between it and now. -/
def ErrorFree (ctx : Context) : Formula Check → History → Prop
  | .atom a, h => ∃ value, a.run { ctx with history := h } = .ok value
  | .top, _ | .bot, _ => True
  | .neg p, h => ErrorFree ctx p h
  | .conj p q, h | .disj p q, h => ErrorFree ctx p h ∧ ErrorFree ctx q h
  | .previous w p, h => InPastWindow w h h.tail → ErrorFree ctx p h.tail
  | .once w p, h => ∀ i < h.length,
    InPastWindow w h (h.drop i) → ErrorFree ctx p (h.drop i)
  | .since w p q, h => ∀ i < h.length,
    InPastWindow w h (h.drop i) →
      ErrorFree ctx q (h.drop i) ∧ ∀ j < i, ErrorFree ctx p (h.drop j)
  | .within scope p, h => ErrorFree ctx p (projectAtHead scope h)

theorem evaluationErrors_once (ctx : Context) (w : Option Nat) (p : Formula Check)
    (h : History) :
    evaluationErrors ctx (.once w p) h = (List.range h.length).flatMap (fun i ↦
      if inWindow w h (h.drop i) then evaluationErrors ctx p (h.drop i) else []) := by
  simp only [evaluationErrors, cachedSuffix_eq_drop]

private theorem flatMap_witnesses (xs : List Nat) (eligible : Nat → Bool) (f : Nat → List String) :
    (xs.filter eligible).flatMap f = xs.flatMap (fun i ↦ if eligible i then f i else []) := by
  induction xs with
  | nil => rfl
  | cons i xs ih => cases h : eligible i <;> simp [h, ih]

private theorem prefix_errors (errors : Nat → List String) (i n : Nat) (hi : i ≤ n) :
    ((List.range n).scanl (fun acc j ↦ (errors j).reverse ++ acc) []).toArray[i]!.reverse =
      (List.range i).flatMap errors := by
  rw [List.getElem!_toArray, getElem!_pos _ i (by simp; omega), List.getElem_scanl,
    List.take_range, Nat.min_eq_left hi, List.flatMap_eq_foldl]
  exact (List.foldl_hom List.reverse (g₁ := fun acc j ↦ (errors j).reverse ++ acc)
    (g₂ := fun acc j ↦ acc ++ errors j) (init := []) (l := List.range i)
    (by intros; simp)).symm

/-- Sharing prefixes preserves the complete diagnostic list, including order and duplicates. -/
theorem evaluationErrors_since (ctx : Context) (w : Option Nat) (p q : Formula Check)
    (h : History) :
    evaluationErrors ctx (.since w p q) h = (List.range h.length).flatMap (fun i ↦
      if inWindow w h (h.drop i) then
        evaluationErrors ctx q (h.drop i) ++ (List.range i).flatMap (fun j ↦
          evaluationErrors ctx p (h.drop j))
      else []) := by
  simp only [evaluationErrors, cachedSuffix_eq_drop, List.reverseAux_eq]
  rw [← flatMap_witnesses]
  apply List.flatMap_congr
  intro i hi
  congr 1
  apply prefix_errors (fun j ↦ evaluationErrors ctx p (h.drop j))
  exact List.le_max?_getD_of_mem hi

theorem evaluationErrors_eq_nil_iff (ctx : Context) (p : Formula Check) (h : History) :
    evaluationErrors ctx p h = [] ↔ ErrorFree ctx p h := by
  induction p generalizing h with
  | atom a => cases ha : a.run { ctx with history := h } <;>
      simp [evaluationErrors, ErrorFree, ha]
  | once w p ih =>
    rw [evaluationErrors_once]
    simp_all [ErrorFree, List.flatMap_eq_nil_iff, List.mem_range, ← inWindow_correct]
  | since w p q ihp ihq =>
    rw [evaluationErrors_since]
    simp_all [ErrorFree, List.flatMap_eq_nil_iff, List.mem_range, ← inWindow_correct]
  | _ => simp_all [evaluationErrors, ErrorFree, ← inWindow_correct]

/-- The runtime allows a call exactly when the context satisfies the pack's LeanLTL meaning. -/
theorem decision_leanLTL_correct (pack : PolicyPack) (ctx : Context) :
    (decidePolicy pack ctx).allow = true ↔
      (historyTrace ctx.history ⊨ pack.toLeanLTL ctx) := by
  simp only [decidePolicy_eq, Bool.and_eq_true, List.isEmpty_iff, authorize_leanLTL_correct]
  rfl

theorem decision_requirement_leanLTL (pack : PolicyPack) (ctx : Context)
    (r : Policy) (mem : r ∈ pack.rules) (scope : r.applies ctx.request.action = true)
    (effect : r.effect = .require) (allowed : (decidePolicy pack ctx).allow = true) :
    historyTrace ctx.history ⊨ r.condition.toLeanLTL (atomValue ctx) :=
  authorized_requirement_leanLTL pack.rules _ _ _ r mem scope effect
    (decision_sound pack ctx allowed)

theorem decision_no_forbid_leanLTL (pack : PolicyPack) (ctx : Context)
    (r : Policy) (mem : r ∈ pack.rules) (scope : r.applies ctx.request.action = true)
    (effect : r.effect = .forbid) (allowed : (decidePolicy pack ctx).allow = true) :
    ¬ (historyTrace ctx.history ⊨ r.condition.toLeanLTL (atomValue ctx)) :=
  authorized_no_forbid_leanLTL pack.rules _ _ _ r mem scope effect
    (decision_sound pack ctx allowed)

end LeanGuard
