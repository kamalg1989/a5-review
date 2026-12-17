| test | CAGR | MaxDD | Calmar | IS_Cal | OOS_Cal | L2y_Cal | L2y_CAGR | worst_yr | mins | idea |
|---|---|---|---|---|---|---|---|---|---|---|
| AGY_R3_VBRAKE_135 | 14.42 | 10.98 | 1.313 | 1.324 | 1.464 | 0.819 | 5.36 | -0.08 | 9.8 | Daily asymmetric vol brake 1.35x 10d |
| AGY_R3_VBRAKE_120_7D | 13.65 | 10.78 | 1.266 | 1.271 | 1.425 | 0.937 | 5.69 | -1.04 | 9.8 | Fast daily vol brake 1.20x 7d |
| AGY_R3_ATRFLOOR_30 | 18.6 | 10.91 | 1.705 | 1.486 | 2.274 | 0.898 | 5.97 | 0.44 | 7.2 | ATR-floor 3.0% cap on inverse-vol sizing |
| AGY_R3_RANKTILT_08 | 18.56 | 10.87 | 1.706 | 1.515 | 2.259 | 0.853 | 5.9 | 0.7 | 6.7 | ATR-floor 2.5% + Rank-tilt 0.8x (leader overweight) |
| AGY_R3_ASYMBUF | 18.27 | 10.39 | 1.759 | 1.512 | 2.252 | 0.759 | 5.24 | -1.18 | 7.1 | Asymmetric buffer: losers 35 / winners 85 |
| AGY_R3_WINSHIELD | 18.65 | 12.85 | 1.452 | 1.278 | 2.095 | 0.715 | 5.21 | -1.26 | 6.4 | Loser buf 35 + SMA50 shield for +25% winners |
| AGY_R3_PYRAMID | 16.44 | 8.53 | 1.926 | 1.592 | 2.763 | 0.815 | 5.1 | 1.54 | 6.8 | Day-5 pyramiding: 70% probe -> +50% if >=+4% |
| AGY_R3_B200_DIR | 18.97 | 12.16 | 1.559 | 1.401 | 1.833 | 0.848 | 6.96 | 0.05 | 6.4 | Directional breadth-smile (0.85x when rising) |
| AGY_R3_OPT_COMBO | 18.37 | 12.36 | 1.487 | 1.214 | 1.869 | 0.717 | 6.38 | -1.63 | 7.1 | Optimistic combo: DF95+DirB200+Tilt+AsymBuf+Pyr |
