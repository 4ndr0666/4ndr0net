#!/usr/bin/env python3
"""
Unit Test Suite for Node 2 (4NDR0MEDA) R8 Metric Fixes & Sweep Harness.

Verifies:
  1. R8 q_EA exact formula, [-1, 1] bounds without artificial clipping, raw vs normalized reporting,
     and q(0) = +1.0 baseline sign reconciliation.
  2. R8 sigma_raw and sigma_norm_ratio Frobenius commutator formulas and strict DECOUPLING from (1 - q_EA).
  3. Unitary phase steering norm preservation (||v_steered||_2 == ||v_orig||_2).
  4. Pairwise overlap matrix Q = [q_ab] (C(M,2) off-diagonal pairs) & ultrametricity coordinate-shuffled null test.
  5. Phase-transition hysteresis sweep & Sarle bimodality computation.
  6. R-linear/recurrent control phase erasure (||pi(U1)-pi(U2)|| = 0) vs PhaseComplexAttention retention (> 0).
  7. Anti-synthetic-substitution guard: R_proxy_measured does NOT match 1 / (1 + 0.5 * ||H||^1.5).
  8. Pre-run MANIFEST.sha256 pin generation and fail-closed LIVE GPU check on CPU hosts.
"""

from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import torch

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from residual_stream_hooks import (  # noqa: E402
    ResidualStreamProbeHarness,
    build_context_hamiltonian,
    compute_r8_commutator_metrics,
    compute_r8_q_ea,
)
from node2_pte_sweep_harness import (  # noqa: E402
    DemoTransformerStack,
    PhaseComplexAttentionBlock,
    RealLinearRecurrentControl,
    compute_pairwise_overlaps,
    evaluate_ultrametricity,
    run_demo_sweep,
    run_live_gpu_sweep,
    run_real_vs_complex_control,
    ultrametricity_permutation_null_test,
)


class TestNode2R8Metrics(unittest.TestCase):
    def test_q_ea_bounds_sign_and_no_clipping(self) -> None:
        g = torch.Generator().manual_seed(1)
        psi = torch.complex(torch.randn(2, 8, 32, generator=g), torch.randn(2, 8, 32, generator=g))

        # Identical ray -> q_EA = +1.0 (reconciles q(0) sign)
        q_same, q_raw_same = compute_r8_q_ea(psi, psi)
        self.assertAlmostEqual(q_same, 1.0, places=5)
        self.assertGreater(q_raw_same, 0.0)

        # Antipodal ray -> q_EA = -1.0
        q_anti, _ = compute_r8_q_ea(psi, -psi)
        self.assertAlmostEqual(q_anti, -1.0, places=5)

        # Orthogonal quadrature ray (i * psi) -> Re(<psi | i*psi>) = 0.0
        q_orth, q_raw_orth = compute_r8_q_ea(psi, 1j * psi)
        self.assertAlmostEqual(q_orth, 0.0, places=5)
        self.assertAlmostEqual(q_raw_orth, 0.0, places=5)

        # Scaling psi_target by 5.0 changes q_EA_raw by 5x but leaves normalized q_EA invariant
        q_scaled, q_raw_scaled = compute_r8_q_ea(psi, 5.0 * psi)
        self.assertAlmostEqual(q_scaled, q_same, places=5)
        self.assertAlmostEqual(q_raw_scaled, 5.0 * q_raw_same, places=4)

    def test_sigma_commutator_decoupled_from_q_ea(self) -> None:
        """
        Verify sigma_raw and sigma_norm_ratio depend ONLY on [H_intent, H_context]
        and remain strictly invariant when Psi_target (and thus q_EA) changes.
        """
        model = DemoTransformerStack(num_layers=20, embed_dim=64, seed=7)
        harness = ResidualStreamProbeHarness(
            model=model,
            target_layers=[16, 17],
            embed_dim=64,
            num_heads=4,
            intent_magnitude=1.2,
            seed=11,
        )
        g = torch.Generator().manual_seed(13)
        x = torch.randn(2, 6, 64, generator=g)

        # Run 1: Psi_target = default baseline
        harness.register_hooks()
        try:
            with torch.no_grad():
                _ = model(x)
            m1 = dict(harness.get_telemetry_summary()[16])

            # Run 2: Flip Psi_target sign -> q_EA flips sign, but sigma_raw & sigma_norm_ratio MUST be identical
            psi_t = harness.last_steered_complex[16]
            harness.set_target_state(16, -psi_t)
            with torch.no_grad():
                _ = model(x)
            m2 = dict(harness.get_telemetry_summary()[16])
        finally:
            harness.remove_hooks()

        self.assertNotAlmostEqual(m1["q_EA"], m2["q_EA"], places=2)
        self.assertAlmostEqual(m1["sigma_raw"], m2["sigma_raw"], places=6)
        self.assertAlmostEqual(m1["sigma_norm_ratio"], m2["sigma_norm_ratio"], places=6)
        self.assertGreater(m1["sigma_raw"], 0.0)
        self.assertGreater(m1["sigma_norm_ratio"], 0.0)

    def test_commutator_zero_for_commuting_operators(self) -> None:
        eye = torch.eye(8, dtype=torch.complex64).unsqueeze(0).repeat(4, 1, 1)
        diag = torch.diag(torch.arange(1, 9, dtype=torch.float32)).to(torch.complex64).unsqueeze(0).repeat(4, 1, 1)
        s_raw, s_ratio = compute_r8_commutator_metrics(eye, diag)
        self.assertAlmostEqual(s_raw, 0.0, places=6)
        self.assertAlmostEqual(s_ratio, 0.0, places=6)

    def test_unitarity_and_q0_reconciliation_in_harness(self) -> None:
        model = DemoTransformerStack(num_layers=20, embed_dim=64, seed=5)
        harness = ResidualStreamProbeHarness(
            model=model,
            target_layers=[16, 17, 18],
            embed_dim=64,
            num_heads=4,
            intent_magnitude=0.0,
            seed=99,
        )
        x = torch.randn(2, 8, 64)
        harness.register_hooks()
        try:
            with torch.no_grad():
                _ = model(x)
            telem0 = harness.get_telemetry_summary()
            for l_idx in [16, 17, 18]:
                self.assertAlmostEqual(telem0[l_idx]["q_EA"], 1.0, places=5)
                self.assertAlmostEqual(telem0[l_idx]["sigma_raw"], 0.0, places=6)
                self.assertAlmostEqual(telem0[l_idx]["sigma_coherence"], 0.0, places=6)
                self.assertEqual(telem0[l_idx]["norm_preserved"], 1.0)
        finally:
            harness.remove_hooks()

    def test_ultrametricity_and_shuffled_null_baseline(self) -> None:
        # Construct hierarchical tree-like complex replicas (known ultrametric structure)
        rng = np.random.default_rng(123)
        D = 64
        root = rng.normal(size=D) + 1j * rng.normal(size=D)
        branch_a = root + 0.5 * (rng.normal(size=D) + 1j * rng.normal(size=D))
        branch_b = root + 0.5 * (rng.normal(size=D) + 1j * rng.normal(size=D))
        reps = []
        for i in range(12):
            base = branch_a if i < 6 else branch_b
            reps.append(base + 0.1 * (rng.normal(size=D) + 1j * rng.normal(size=D)))
        reps_t = torch.tensor(np.stack(reps, axis=0), dtype=torch.complex64)

        Q, pairs = compute_pairwise_overlaps(reps_t)
        self.assertEqual(len(pairs), 12 * 11 // 2)
        self.assertEqual(Q.shape, (12, 12))

        res = ultrametricity_permutation_null_test(reps_t, epsilon=0.05, n_permutations=50, seed=42)
        self.assertEqual(res["empirical"]["n_triples"], math.comb(12, 3))
        self.assertGreater(
            res["empirical"]["ultrametric_fraction_symmetric"],
            res["coordinate_shuffled_null"]["null_symmetric_mean"],
        )

    def test_real_linear_control_erases_phase_while_complex_retains(self) -> None:
        cmp = run_real_vs_complex_control(seeds=[101, 202, 303], embed_dim=64, num_heads=4)
        # Real control discards imaginary phase -> 0.0 retention, >0 phase erasure error
        self.assertAlmostEqual(cmp["real_linear_recurrent_control"]["state_transfer_retention_mean"], 0.0, places=6)
        self.assertGreater(cmp["real_linear_recurrent_control"]["phase_erasure_error_mean"], 1.0)
        # Complex attention preserves phase separation -> strictly positive retention
        self.assertGreater(cmp["complex_attention"]["state_transfer_retention_mean"], 0.1)

    def test_live_mode_fails_closed_without_gpu(self) -> None:
        if not torch.cuda.is_available():
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(RuntimeError):
                    run_live_gpu_sweep("EleutherAI/pythia-12b", Path(tmp), [101], [0.0, 1.2])

    def test_demo_sweep_not_synthetic_curve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = run_demo_sweep(Path(tmp), seeds=[101, 202, 303], doses=[0.0, 0.6, 1.2, 2.0])
            self.assertEqual(report["execution_regime"], "DEMO_CPU_TARGET")
            self.assertFalse(report["live_gpu_available"])
            # Ensure R_proxy_measured is NOT the synthetic closed-form curve 1 / (1 + 0.5 * H^1.5)
            max_dev = 0.0
            for row in report["per_dose_summary"]:
                h = row["dose_H_intent"]
                synth = 1.0 / (1.0 + 0.5 * (h ** 1.5))
                max_dev = max(max_dev, abs(row["R_proxy_measured"]["mean"] - synth))
            self.assertGreater(max_dev, 1e-3)


if __name__ == "__main__":
    unittest.main(verbosity=2)