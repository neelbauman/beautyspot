# Restore

キャッシュから読み出した値を、関数の戻り値アノテーションに従って元の型へ復元するモジュールです。
利用者が直接呼び出す必要はありません（`@spot.mark` が内部で使用します）。

動作の説明は [戻り値の保存と復元](../guides/serialization.md) を、設計の背景は [設計判断とその理由](../design_decisions.md#return-types) を参照してください。

::: beautyspot.restore
