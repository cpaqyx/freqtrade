"""Bitget 多币种日线动态止损策略支撑模块（BTC/ETH/SOL 等，不绑定具体币种）。

- 代码与配置统一放在 user_data/bitget_dynamic_sell/，运行数据放在 user_data/data_bitget_live/<coin>/。
- 运行期行情/资金费全部来自 Bitget 永续公共接口；模型沿用 qlib 导出的 LightGBM 模型。
- 日线口径：Bitget 1d 默认 1Dutc，以 UTC 00:00（北京 08:00）为日界。
"""
