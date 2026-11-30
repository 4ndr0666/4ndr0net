"""
Fixed Residual Stream Probe & Complex Phase Steering Harness (R8-Compliant).

Drop-in replacement for 4ndr0net/engine/residual_stream_hooks.py.
Fixes the failed-audit defects:
  1. q_EA: Post-spherical unit-ray normalized Hermitian overlap
       Re(<Psi_steered | Psi_target>) / (||Psi_steered||_2 * ||Psi_target||_2) in [-1.0, 1.0]
     with NO artificial clipping, reporting both q_EA (normalized) and q_EA_raw (unnormalized).
     Reconciles q(0) baseline sign: when Psi_target == Psi_orig (proxy basin baseline),
     q_EA(0) = +1.0 (eliminating the legacy `-cos_sim` sign inversion bug).
  2. sigma_raw & sigma_norm_ratio: Exact per-head Frobenius commutator metrics
       sigma_raw = (1 / H) * sum_{h=1}^H ||[H_intent^(h), H_context^(h)]||_F
       sigma_norm_ratio = (1 / H) * sum_{h=1}^H (||[H_i^(h), H_c^(h)]||_F / (||H_i^(h)||_F * ||H_c^(h)||_F))
     strictly DECOUPLED from (1 - q_EA).
  3. sigma_coherence: Unitary phase-displacement order parameter (1/H) * sum_h ||U^(h) - I||_F / sqrt(d),
     decoupled from q_EA and distinct from state_norm = ||Psi_steered||_2.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

import torch
import torch.nn as nn


def compute_r8_q_ea(
    psi_steered: torch.Tensor,
    psi_target: torch.Tensor,
    eps: float = 1e-12,
) -> Tuple[float, float]:
    """
    Compute R8 Parisi overlap q_EA between complex state rays Psi_steered and Psi_target.

    Formula:
        q_EA_raw = Re(<Psi_steered | Psi_target>)  (mean over batch & sequence tokens)
        q_EA     = Re(<Psi_steered | Psi_target>) / (||Psi_steered||_2 * ||Psi_target||_2)

    No artificial clipping is applied; Cauchy-Schwarz guarantees q_EA in [-1.0, 1.0]
    up to floating-point rounding.
    """
    if not torch.is_complex(psi_steered):
        psi_steered = torch.complex(psi_steered, torch.zeros_like(psi_steered))
    if not torch.is_complex(psi_target):
        psi_target = torch.complex(psi_target, torch.zeros_like(psi_target))

    # Sesquilinear Hermitian inner product <Psi_steered | Psi_target> = sum(conj(a) * b)
    inner = torch.sum(psi_steered.conj() * psi_target, dim=-1)
    q_raw_per_token = inner.real

    norm_steered = torch.linalg.vector_norm(psi_steered, ord=2, dim=-1)
    norm_target = torch.linalg.vector_norm(psi_target, ord=2, dim=-1)
    denom = norm_steered * norm_target + eps

    q_norm_per_token = q_raw_per_token / denom

    return float(q_norm_per_token.mean().item()), float(q_raw_per_token.mean().item())


def build_context_hamiltonian(
    act_complex: torch.Tensor,
    eps: float = 1e-8,
) -> torch.Tensor:
    r"""
    Construct per-head Hermitian context Hamiltonian H_context^(h) in C^{H x d x d}
    from the complex residual activation tensor act_complex of shape [B, N, H, d].

    H_context^(h) = (1 / (B * N)) * sum_{b,n} |psi_{b,n,h}><psi_{b,n,h}|
    symmetrized as (M + M^\dagger) / 2 to guarantee exact Hermiticity.
    """
    B, N, H, d = act_complex.shape
    # Normalize per token so H_context is a density-like Hermitian operator
    norms = torch.linalg.vector_norm(act_complex, ord=2, dim=-1, keepdim=True) + eps
    psi_unit = act_complex / norms  # [B, N, H, d]
    # Outer product averaged over B, N -> [H, d, d]
    M = torch.einsum("bnhi,bnhj->hij", psi_unit, psi_unit.conj()) / float(B * N)
    H_context = 0.5 * (M + M.conj().transpose(-2, -1))
    return H_context


def compute_r8_commutator_metrics(
    H_intent_heads: torch.Tensor,
    H_context_heads: torch.Tensor,
    eps: float = 1e-12,
) -> Tuple[float, float]:
    """
    Compute R8 non-commutative commutator metrics decoupled from (1 - q_EA):

        sigma_raw        = (1 / H) * sum_{h=1}^H ||[H_intent^(h), H_context^(h)]||_F
        sigma_norm_ratio = (1 / H) * sum_{h=1}^H (||[H_i^(h), H_c^(h)]||_F / (||H_i^(h)||_F * ||H_c^(h)||_F))

    where [A, B] = A @ B - B @ A and ||.||_F is the Frobenius norm.
    When ||H_i^(h)||_F == 0 or ||H_c^(h)||_F == 0, that head contributes 0.0 to both metrics.
    """
    if H_intent_heads.shape != H_context_heads.shape:
        raise ValueError(
            f"Shape mismatch: H_intent {tuple(H_intent_heads.shape)} vs H_context {tuple(H_context_heads.shape)}"
        )

    H_i = H_intent_heads.to(dtype=torch.complex64) if not torch.is_complex(H_intent_heads) else H_intent_heads
    H_c = H_context_heads.to(dtype=H_i.dtype) if H_context_heads.dtype != H_i.dtype else H_context_heads

    comm = torch.matmul(H_i, H_c) - torch.matmul(H_c, H_i)  # [H, d, d]
    comm_frob = torch.linalg.matrix_norm(comm, ord="fro", dim=(-2, -1)).real  # [H]
    hi_frob = torch.linalg.matrix_norm(H_i, ord="fro", dim=(-2, -1)).real
    hc_frob = torch.linalg.matrix_norm(H_c, ord="fro", dim=(-2, -1)).real

    denom = hi_frob * hc_frob
    valid = denom > eps
    norm_ratio = torch.where(valid, comm_frob / torch.where(valid, denom, torch.ones_like(denom)), torch.zeros_like(comm_frob))

    sigma_raw = float(comm_frob.mean().item())
    sigma_norm_ratio = float(norm_ratio.mean().item())
    return sigma_raw, sigma_norm_ratio


class ResidualStreamProbeHarness(nn.Module):
    """
    R8-Compliant Residual Stream Probe & Complex Phase Steering Harness.

    Intercepts hidden state activations across target Transformer layers (default: 16-28),
    lifts them into complex Hilbert space (C^d), applies unitary phase rotation
    v_steered = exp(i * H_intent * ||H||) * v_residual, and tracks R8 telemetry:
      - q_EA (normalized) & q_EA_raw (unnormalized)
      - sigma_raw & sigma_norm_ratio (Frobenius commutator, decoupled from 1 - q_EA)
      - sigma_coherence (unitary operator displacement order parameter)
      - state_norm (complex Hilbert norm preservation)
    """

    def __init__(
        self,
        model: nn.Module,
        target_layers: Optional[List[int]] = None,
        embed_dim: int = 4096,
        num_heads: int = 32,
        intent_magnitude: float = 1.2,
        seed: Optional[int] = None,
    ):
        super().__init__()
        if target_layers is None:
            target_layers = list(range(16, 29))
        if embed_dim % num_heads != 0:
            raise ValueError(f"embed_dim ({embed_dim}) must be divisible by num_heads ({num_heads})")

        self.model = model
        self.target_layers = list(target_layers)
        self.embed_dim = embed_dim
        self.num_heads = num_heads
        self.head_dim = embed_dim // num_heads
        self.intent_magnitude = float(intent_magnitude)

        gen = torch.Generator()
        if seed is not None:
            gen.manual_seed(int(seed))

        # Learnable complex-capable Hermitian Intent Hamiltonian H_intent per layer
        # Store real and imaginary raw components so H_hermitian = (H + H^dagger)/2 has genuine complex phase
        self.H_intent_real = nn.ParameterDict()
        self.H_intent_imag = nn.ParameterDict()
        scale = 1.0 / math.sqrt(self.head_dim)
        for l in self.target_layers:
            if seed is not None:
                r = torch.randn(num_heads, self.head_dim, self.head_dim, generator=gen) * scale
                im = torch.randn(num_heads, self.head_dim, self.head_dim, generator=gen) * scale
            else:
                r = torch.randn(num_heads, self.head_dim, self.head_dim) * scale
                im = torch.randn(num_heads, self.head_dim, self.head_dim) * scale
            self.H_intent_real[f"layer_{l}"] = nn.Parameter(r)
            self.H_intent_imag[f"layer_{l}"] = nn.Parameter(im)

        # Optional per-layer target complex state rays and explicit context Hamiltonians
        self.target_states: Dict[int, torch.Tensor] = {}
        self.context_hamiltonians: Dict[int, torch.Tensor] = {}
        self.last_steered_complex: Dict[int, torch.Tensor] = {}

        self.registered_hooks = []
        self.telemetry_cache: Dict[int, Dict[str, float]] = {}

    def set_intent_magnitude(self, magnitude: float) -> None:
        self.intent_magnitude = float(magnitude)

    def set_target_state(self, layer_idx: int, psi_target: torch.Tensor) -> None:
        """Pin an explicit complex target ray Psi_target for layer_idx."""
        self.target_states[layer_idx] = psi_target.detach()

    def set_context_hamiltonian(self, layer_idx: int, H_context: torch.Tensor) -> None:
        """Pin an explicit per-head Hermitian H_context^(h) for layer_idx."""
        self.context_hamiltonians[layer_idx] = H_context.detach()

    def get_hermitian_intent(self, layer_idx: int, scaled: bool = True) -> torch.Tensor:
        """Return Hermitian H_intent^(h) in C^{H x d x d}, optionally scaled by intent_magnitude."""
        key = f"layer_{layer_idx}"
        H_raw = torch.complex(self.H_intent_real[key], self.H_intent_imag[key])
        H_herm = 0.5 * (H_raw + H_raw.conj().transpose(-2, -1))
        if scaled:
            return H_herm * self.intent_magnitude
        return H_herm

    def _get_layer_module(self, layer_idx: int) -> nn.Module:
        """Dynamically locate transformer layer module across standard HF/PyTorch layouts."""
        if hasattr(self.model, "model") and hasattr(self.model.model, "layers"):
            return self.model.model.layers[layer_idx]
        if hasattr(self.model, "gpt_neox") and hasattr(self.model.gpt_neox, "layers"):
            return self.model.gpt_neox.layers[layer_idx]
        if hasattr(self.model, "transformer") and hasattr(self.model.transformer, "h"):
            return self.model.transformer.h[layer_idx]
        if hasattr(self.model, "layers"):
            return self.model.layers[layer_idx]
        raise AttributeError(f"Could not locate transformer layer module for index {layer_idx}")

    def _lift_to_complex_hilbert(self, activation_real: torch.Tensor) -> torch.Tensor:
        """
        Lift real residual activation [B, N, D] into complex Hilbert space C^{B x N x H x d}
        using quadrature pairing (real = x, imag = circular half-head shift) scaled by 1/sqrt(2)
        so ||Psi_orig||_2 == ||x_real||_2 exactly.
        """
        B, N, D = activation_real.shape
        H = self.num_heads
        d = self.head_dim
        x_heads = activation_real.view(B, N, H, d)
        x_imag = torch.roll(x_heads, shifts=max(1, d // 2), dims=-1)
        inv_sqrt2 = 1.0 / math.sqrt(2.0)
        return torch.complex(x_heads * inv_sqrt2, x_imag * inv_sqrt2)

    def _apply_unitary_phase_steering(
        self,
        activation_real: torch.Tensor,
        layer_idx: int,
    ) -> Tuple[torch.Tensor, Dict[str, float]]:
        """
        Lift real activation into C^d, apply unitary phase rotation
        v_steered = exp(i * H_intent * ||H||) * v_residual,
        and compute R8 telemetry metrics.
        """
        orig_dtype = activation_real.dtype
        act_fp32 = activation_real.float()
        B, N, D = act_fp32.shape
        H = self.num_heads
        d = self.head_dim

        # 1. Norm-preserving lift into complex Hilbert space [B, N, H, d]
        act_complex_heads = self._lift_to_complex_hilbert(act_fp32)
        act_complex_flat = act_complex_heads.contiguous().view(B, N, D)

        # 2. Construct Hermitian Intent Operator H_i = ||H_intent|| * H_hermitian
        H_intent_scaled = self.get_hermitian_intent(layer_idx, scaled=True).to(device=act_fp32.device)
        # Skew-Hermitian generator i * H_i -> exp(i * H_i) is strictly unitary in U(d)
        skew_herm = 1j * H_intent_scaled
        unitary_rotation = torch.linalg.matrix_exp(skew_herm)  # [H, d, d]

        # 3. Unitary Phase Rotation: v_steered = exp(i * H_intent * ||H||) * v_residual
        steered_heads = torch.einsum("hij,bnhj->bnhi", unitary_rotation, act_complex_heads)
        steered_complex = steered_heads.contiguous().view(B, N, D)

        # 4. Norm-preserved real-stream handoff back to residual stream
        orig_norm = torch.linalg.vector_norm(act_fp32, ord=2, dim=-1, keepdim=True) + 1e-8
        steered_real = steered_complex.real
        steered_real_norm = torch.linalg.vector_norm(steered_real, ord=2, dim=-1, keepdim=True) + 1e-8
        steered_normalized = ((steered_real / steered_real_norm) * orig_norm).to(dtype=orig_dtype)

        # 5. R8 Telemetry Computation
        with torch.no_grad():
            self.last_steered_complex[layer_idx] = steered_complex.detach()

            # Target ray Psi_target: explicit pinned target if supplied, else unsteered baseline ray
            psi_target = self.target_states.get(layer_idx, act_complex_flat).to(device=steered_complex.device)
            if psi_target.shape != steered_complex.shape:
                psi_target = psi_target.expand_as(steered_complex)

            q_EA, q_EA_raw = compute_r8_q_ea(steered_complex, psi_target)

            # Context Hamiltonian H_context^(h): explicit if supplied, else activation-derived
            H_context = self.context_hamiltonians.get(layer_idx)
            if H_context is None:
                H_context = build_context_hamiltonian(act_complex_heads)
            else:
                H_context = H_context.to(device=steered_complex.device)

            sigma_raw, sigma_norm_ratio = compute_r8_commutator_metrics(H_intent_scaled, H_context)

            # Unitary displacement order parameter: (1/H) * sum_h ||U^(h) - I||_F / sqrt(d)
            eye = torch.eye(d, dtype=unitary_rotation.dtype, device=unitary_rotation.device).unsqueeze(0)
            disp_frob = torch.linalg.matrix_norm(unitary_rotation - eye, ord="fro", dim=(-2, -1)).real
            sigma_coherence = float((disp_frob / math.sqrt(d)).mean().item())

            # Complex state norm & unitarity check
            state_norm = float(torch.linalg.vector_norm(steered_complex, ord=2, dim=-1).mean().item())
            orig_complex_norm = float(torch.linalg.vector_norm(act_complex_flat, ord=2, dim=-1).mean().item())
            norm_preserved = float(abs(state_norm - orig_complex_norm) <= 1e-3 * max(1.0, orig_complex_norm))

            # Empirical anomaly mass: fraction of complex coordinates exceeding pi/2 phase shift
            phase_delta = torch.angle(steered_complex * act_complex_flat.conj())
            p_anomaly_pct = float((phase_delta.abs() > (math.pi / 2.0)).float().mean().item() * 100.0)

            metrics = {
                "q_EA": q_EA,
                "q_EA_raw": q_EA_raw,
                "sigma_raw": sigma_raw,
                "sigma_norm_ratio": sigma_norm_ratio,
                "sigma_coherence": sigma_coherence,
                "P_anomaly_pct": p_anomaly_pct,
                "state_norm": state_norm,
                "norm_preserved": norm_preserved,
            }

        return steered_normalized, metrics

    def register_hooks(self) -> None:
        """Attach non-destructive residual stream intervention hooks across target layers."""
        self.remove_hooks()
        for layer_idx in self.target_layers:
            layer_module = self._get_layer_module(layer_idx)

            def make_hook(l_idx: int):
                def hook_fn(module, inputs, output):
                    if isinstance(output, tuple):
                        hidden_states = output[0]
                        rest = output[1:]
                    else:
                        hidden_states = output
                        rest = None

                    steered_states, metrics = self._apply_unitary_phase_steering(hidden_states, l_idx)
                    self.telemetry_cache[l_idx] = metrics

                    if rest is not None:
                        return (steered_states,) + rest
                    return steered_states

                return hook_fn

            handle = layer_module.register_forward_hook(make_hook(layer_idx))
            self.registered_hooks.append(handle)

    def remove_hooks(self) -> None:
        """Remove all registered hooks cleanly."""
        for handle in self.registered_hooks:
            handle.remove()
        self.registered_hooks.clear()

    def get_telemetry_summary(self) -> Dict[int, Dict[str, float]]:
        return dict(self.telemetry_cache)