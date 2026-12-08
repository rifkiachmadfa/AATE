# AI/ML — Early Integration Policy

## Purpose
AI/ML is included early as a decision-support layer to improve regime context and opportunity ranking. It does not control execution and is not a substitute for risk rules.

## Initial model outputs
- `regime_probabilities`: probabilities for supported regimes.
- `entry_quality_score`: calibrated/ranked quality score.
- `p_target_before_stop`: probability target barrier is reached before stop or time barrier.
- `anomaly_score`: abnormal market condition score.

## Model candidates
Start with interpretable baselines (Logistic Regression, Random Forest, LightGBM/XGBoost where appropriate). Compare against rule-only baseline. Do not adopt deep learning merely for complexity. Use HMM/clustering only if it adds measurable out-of-sample value.

## Labels and leakage controls
Use event-based or triple-barrier labels: target, stop, and maximum holding-time barrier. Labels must use only information available after the decision timestamp. Use chronological splits and purged/embargoed validation where overlapping labels can leak. No random shuffle split for time series.

## Calibration and governance
- Calibrate probabilities on validation data.
- Track model version, feature schema, training window and dataset hash.
- Compare against simple baseline and rule-only strategy.
- Monitor calibration drift, feature drift, missing values and inference latency.
- If model is unavailable, stale, out-of-distribution or fails validation: fall back to rule-based safe behavior; never loosen risk controls.
- Model thresholds are selected through walk-forward testing, not guessed.

## Authority
ML may rank or veto/penalize opportunities, but cannot increase risk budget, disable blockers, widen stops or submit orders. Risk Engine retains final authority.
