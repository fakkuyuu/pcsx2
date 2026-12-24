# PCSX2 Frame IDs と OBS R5.18 の時刻照合

このフォークでの計測用に作った AI 支援による実験実装です。実機での映り込み、負荷、ゲームごとの動作は要検証です。

## ビルド

基準コミットは 3333b2fb51b9eb9a588a5f5cc713d49af8905bcf です。Windows では依存ライブラリを用意し、リポジトリのルートで以下を実行します。Actions の Windows Builds では「AVX2 / Clang AVX2」が対応します。

```powershell
msbuild PCSX2_qt.slnx /m:4 /p:Platform=x64 "/p:Configuration=Release Clang AVX2"
```

照合とテストのコマンドは tools/frame-timing で実行してください。

## 設定と保存先

PCSX2 の「設定」→「On-Screen Display」に次のチェック項目があります。グローバルとゲーム別設定に対応します。入力記録用の「Show Input Recording Status」や FPS の設定とは独立し、3項目とも初期値はオフです。

| Show Frame IDs | Log Frame Timing to CSV | 動作 |
|---|---|---|
| オフ | オフ | 番号描画なし、記録用スレッド・ファイルなし |
| オン | オフ | 番号だけを ImGui で表示 |
| オフ | オン | CSV 記録のみ |
| オン | オン | 初回の照合に推奨。画面と CSV を同じ提出情報から生成 |

**Show Frame Pacing** は上の2項目と独立した目視用の表示です。これだけをオンにしても動作します。CSV は作成しません。照合するときは3項目をすべてオンにします。

CSV は PCSX2 の **ログフォルダー** に出ます。通常はデータフォルダー配下の logs で、Folders の Logs に別の場所が指定されているとそのパスを使います。起動時または記録オン時にコンソールへ「FrameTiming CSV:」と出力先が出ます。ファイルログが有効な場合は emulog.txt でも確認できます。スナップショットやセーブステートの場所から推定しないでください。

- ファイル名は FrameTiming-YYYYMMDD-HHMMSS-mmm-PID-通番.csv。排他的に新規作成し、既存ファイルに追記や上書きをしません。ゲーム実行中に記録を切って入れ直すと別セッションになります。
- 記録をオフにすると未出力の行を回収し、log_end を書いて閉じます。CSV を回収するときはゲームや OBS を終了する必要はありません。強制終了や I/O エラーでは最後の行がない場合があります。
- 記録用に固定 8,192 行のキューを用意します。満杯または競合時の再試行上限で行を捨て、lost_total を増やします。ログスレッドが約40msごとにまとめて整形・書き出しします。切替時にはファイルの開閉やスレッド終了待ちがあります。フレームごとの同期書き込み、GPU 読み戻し、完了待ちや追加 Present はありません。
- 60fpsの通常再生で1秒あたり約240行になります。長時間の計測前には十分なディスク空き容量を確保してください。

## 映像の読み方と除外範囲

- V は CPU 側の垂直同期通番です。同じゲーム画像が複数の V にまたがることがあります。P は実際に呼ばれた Direct3D 11 の Present または Vulkan の vkQueuePresentKHR の試行通番です。失敗した API 呼び出しにも P があります。呼び出し前に取りやめた場合は P が空欄です。
- V と P は最低9桁、プロセス内の通番です。記録オン時に1から始まるとは限りません。ステート読込・再生ループ・CSVのオンオフで巻き戻しません。プロセスを再起動したら別の計測として扱います。
- 表示形式は「V 000092963   P 000092951」。描画ターゲット左上を原点に、元画像のピクセルで文字開始は (12,12)、黒の縁取り1px、黒半透明背景は (8,8) から (16＋文字列実測幅,16＋文字サイズ) です。等幅フォントを使用し、FPS等の表示に上部の領域を予約します。
- W,H をゲームキャプチャの変形前のバックバッファー幅・高さ、N を文字数（通常25）とすると、文字サイズ S は max(1, min(32, floor(H/45), floor((W−24)/N))) px です。1920×1080 なら24px。**番号のみの場合、映像差分の除外は上端から S＋20 行を幅全体にわたり除外**すれば安全です。1080pなら y=0～43 の44行です。範囲を狭める場合は上記の背景矩形の外に数pxの余白を付けます。OBSで拡縮、余白追加、切り抜きをした場合はソースの座標を出力座標へ変換してください。FPSや他のOSDも別途除外してください。
- 番号はゲームの画像と同じバックバッファーに描き込みます。OBS のゲームキャプチャに入る設計ですが、実際に映るかは確認が必要です。OBS の既存ハッシュは OSD の変化を含み得ます。osd=1 は描画命令を作ったことを示します。実際の画面表示やキャプチャの成功までは分かりません。
- 同じテクスチャの再描画では元の V を使い、P が進みます。スワップチェーン初期化などの消去提出は maintenance で V は空欄です。未確定の V に偽の数字を出しません。未対応APIは unsupported_api とし、DX11、Vulkan のみを対象にします。

### Show Frame Pacing の読み方

- 水色のマーカーは24マスを左から右に進みます。位置は左から (P−1) mod 24、左端を0とします。再描画を含め、提出のたびに1マス移動して右端の次は左端に戻ります。録画をコマ送りしたときにマーカーが止まったり、途中のマスを飛び越えたりしたら、隣のコマのV・PとCSVで調べます。24の倍数だけ進むと同じ位置になるため、マーカー単独では判定できません。
- 赤の「GAP 48.2ms  P 000092951」は、Vが1進んだのに、直前の提出開始からP 92951の提出開始まで48.2msかかった例です。これまでの最大31区間の実測中央値（偶数なら中央2値の大きい方）の1.5倍を超えると表示します。初めの8区間は基準を集めます。API内の処理時間は別途CSVで確認します。
- 黄の「V+2 33.4ms  P 000092951」は、前の提出からVが2進んだ例です。意図的な描画省略を含むため、CSVのskipとreasonを確認します。30fps動作などでは繰り返し出る場合があります。
- 提出直前の時刻を使うため、警告は次の描画から約1秒間残ります。警告内のPは該当したときのPです。赤を優先し、同種の警告が続いたら最新のものに更新します。一時停止・再描画・ステート読込・ループ・API変更などの境界では比較をリセットします。
- OBS側だけで取得や合成が抜けてもPCSX2は検出できません。録画でマーカーとPの動きを確認してください。ゲーム画像自体のアニメーションの停止は検出しません。警告がないことは録画の滑らかさを保証しません。
- 映像差分から除く高さは、番号かマーカーの片方だけなら S＋20 行、両方なら 2×S＋28 行です。番号なしでは N=25 を使用します。1080pでは片方44行、両方76行です。マーカーは番号があればその下、なければ番号と同位置から始まります。横の警告文も含めて上端の該当行を除外してください。
- CSV形式は従来どおりで、osd列はV・Pの文字を描いた場合だけ1になります。目印だけなら0です。

## 記録地点

| event | 時刻と意味 |
|---|---|
| cpu | VMManager::Internal::VSyncOnCPUThread の冒頭で V を決定。mode は normal / record / replay |
| enqueue | MTGS の VSync 命令に V と source_segment を格納する時点。送信確定直前 |
| gs | MTGS が命令を読み出した時点。Gradius 用の判定・GS フラッシュ・Merge より前 |
| present | Present 実行前後の生 QPC と ns、同一の V・P、API 名、符号付き result |
| skip | 描画省略。reason に duplicate、throttle、no_surface、fullscreen_lost、surface_lost、acquire_failed、render_pass_failed、device_lost、submit_failed 等。submit_failed の result は vkQueueSubmit の結果 |
| pause / resume / reset / loop | 停止、再開、リセット、キー再生のループ試行。loop の後に読込やリセットの行が続く |
| load_begin / load_done / load_failed | ステート読込の開始、成功、失敗 |
| abandoned | CPUで採番後にリセットや読込等で通常の送信経路を通らなかった V |
| log_start / log_end | 記録ファイルの境界。最終 lost_total も確認 |

通常は VSyncStart → CPU → Throttle(true) → MTGS → 入力ポーリングです。Advanced Frame Display の場合は VSyncEnd の Throttle(false) 後に送信します。いずれも CPU で保持した V を MTGS の既存パケット末尾12バイトに格納し、リング末尾をまたぐ場合もマスクします。新しいイベントで最新 CPU 番号だけを読み直す処理はありません。セーブステートには新しいフィールドを追加しません。復元直後に対応するCPUイベントが存在しない場合は V が空欄になり得ます。

BeginPresent が成功してから表示用の P を仮決定し、API 呼び出し直前に確定します。Vulkan はこの版では同一GSスレッドです。SubmitCommandBuffer へ値を渡し、vkQueueSubmit 失敗で vkQueuePresentKHR に進まない場合は P を消費しません。将来、複数スレッドによる非同期提出に変更する場合は P の予約順を再検討してください。

session はファイル名の拡張子を除いた値です。segment はイベントを受けた区間、source_segment は元の V の発生区間です。処理中の一時停止等で両者は異なる場合があります。paused、redraw、blank、idle、registers_written、sprite_blit は観測補助です。blank は Merge が映像を作れなかった場合等を指し、黒い画像全般を検出しません。イベントの切替直前後では片側しか記録されないことがあります。

## OBS R5.18 の時計を確認した箇所

確認したコミットは `bccf831aa` です。

- `graphics-hook.c` の os_gettime_ns は QPC 生値を double に変換して 10⁹ 倍し、周波数で除算して uint64 に変換します。`graphics-hook.h` の paced_capture_ready と paced_mark_publish がフック・公開の時刻源です。DX11 は paced-textures.hpp、Vulkan は vulkan-capture.c と vulkan-pacing.h を経由します。
- `paced-copy.h` では取得したスロットのシーケンスを確認して hook_ns と publish_ns を採用します。保持中には欠測があります。acquired_ns は共有テクスチャの取得時点です。
- `platform-windows.c` と util_uint64.h は QPC を整数で ns に変換します。`obs-video.c` がこの時刻で video_time を初期化し、出力周期単位で進めます。`pixel-probe.h` の frame / miss の cts_ns は obs_get_video_frame_time() に由来する合成基準時刻です。実処理の開始時刻・完了時刻とは異なります。
- PCSX2 は QPC の読み値 q と周波数 f を出し、整数演算で (q div f)×10⁹＋floor((q mod f)×10⁹/f) を計算します。OBS 本体と原点・単位・切り捨てが一致します。フックとは double の丸め差があり得ます。同じ Windows の同じ起動中に同時取得したデータを使います。PCの日時はファイル名だけに使用します。
- 大きな整数のまま扱ってください。Excel 等で直接開いて保存すると ns の下位桁が失われる場合があります。欠測や時刻0から差分を計算しません。

## 新規測定の照合

1. PCSX2 で番号表示とCSV記録をオンにし、OBS R5.18 のゲームキャプチャで同時に新しい録画と診断CSVを取得します。過去の測定の番号差は利用しません。
2. 前後数コマについて動画に映った V と P を seen-template.csv のコピーに転記します。video_frame は動画の0始まりの番号です。source と obs_frame は独立した根拠で特定できたときだけ記入します。未確定なら空欄で構いません。動画の番号を obs_frame に転記しないでください。
3. Python 3.9 以降で次を実行します。引数は例です。既存の出力先には書き込みません。大きなファイルでは一時データベースと出力CSVの空き容量が必要です。

```powershell
py -3 align_frames.py "FrameTiming-new.csv" "R510-new.csv" --seen seen.csv --out run01
```

画面番号がないときは --seen を省略できます。複数のソースがあるときは --source で絞ります。例は --source 2 です。

| ファイル | 内容 |
|---|---|
| timeline.csv | PCSX2 と OBS のイベントを QPC 由来の絶対 ns でソート。obs.cts は基準時刻 |
| pcsx2.csv | Vで結合したCPU、送信、GS、提出前後の時刻、間隔と各段階の経過時間 |
| obs_matches.csv | OBS の frame と seq の増分、hook、publish、acquired、時刻照合の候補Pと判定 |
| video_ids.csv | 読み取った動画番号と V・P、対応する OBS 候補、矛盾や繰り返し |
| summary.txt | 欠落、未完了、候補・矛盾の集計 |

照合は hook_ns が Present の開始から復帰の間にあるかを調べます。前後1,000nsを候補探索の余白とし、余白だけの一致は tolerance_only と明示します。--tolerance-ns 0 で厳密にできます。候補なしは outside、複数は ambiguous、取得時刻不明は missing_hook として残します。hook_drop / hook_catchup は取得画像の証拠に使いません。OBS の seq と PCSX2 の P はそれぞれ独立しています。時刻が一致しても映像の対応は仮説です。動画のV・Pと順序を照合し、anchor_conflict、repeat_or_out_of_order、欠測がある区間は保留します。

### どこから遅れたか

- 同一区間の直前のイベントから順に確認します。review の間隔検出は、直前に8件以上あるときの最大121件の正の間隔の中央値の1.5倍超です。60.000 と 60000/1001 を固定周期で判定しません。倍速や意図的な間引き、区間境界は別に読みます。
- cpu_gap_ms が最初に伸びたら、前フレームの送信待ちや速度制限も確認します。cpu_to_enqueue_ms には速度制限が含まれます。enqueue_to_gs_ms の増加はキュー滞留の手掛かりです。gs_to_present_ms にはマージ、画像取得、描画準備、Vulkan の送信処理も含まれます。
- present_call_ms が増えた場合は同じ P の hook_ns、publish_ns、acquired_ns と前後の PCSX2 提出を確認します。OBS フックは API 呼び出し時間に含まれ得ます。Present 復帰は液晶表示完了を保証しません。表示段階が疑わしい場合は同じ時間軸の PresentMon / ETW を追加します。
- PCSX2 の before_gap_ms と present_call_ms が安定していれば、フック間隔、公開まで、取得まで、OBS の frame_step / seq_step / cts_gap_ms の順に異常を探します。frame_step が2で seq_step が1でも原因を確定できません。Map やプレビュー Present の所要時間は、このCSVにない場合は別の OBS 計測ログと照合してください。
- V が同じで P が進み redraw=1 なら同一画像の再提出です。V が進んでもゲーム側が同じ絵を出すことがあります。静止、暗転、低い内部FPSは番号領域を除いた画像とプレイ内容で見分けます。skip は reason を参照します。リプレイの同期ずれは同じ記録・初期状態の別周回と比較し、ゲーム内の挙動や入力の記録で確認します。番号の重複だけで決めません。

## 検証状況

- 確認済み。指定先端と基準コミットの一致、修正対象の既存ファイルの Git blob ハッシュ、別作業コピーでの git apply --check / git apply / git diff --check、Qt UI と Visual Studio プロジェクト XML。
- Linux の GCC 14、C++20 で実装ロガーと実コードから抽出した計測箇所をテスト。描画先とAPIは模擬です。CPU先行、リング末尾、再描画、両設定の独立、休止・再開・読込・ループのイベント、DX11 成功、Vulkan の送信失敗・Present エラー、CSV 再作成、バッファ飽和、整数換算を確認しました。ASan・UBSan でも実施し、環境制約で LeakSanitizer は無効にしています。
- 模擬呼び出しから実装ロガーが書き出したCSVと模擬OBSの4件を照合しました。Python の合成データで60Hz、60000/1001、複数候補、時刻欠落、番号飛び、画面番号との一致と矛盾、既存出力先保護を確認しました。
- 未検証。実機でのゲームと連続ループ、通常プレイでの可読性、実際のステート読込、実機での負荷、DX11・Vulkan ドライバーの動作、OBS 映像と実際のCSVの対応、過去の引っかかりの原因です。

再テストは適用したソースを指定して Linux で次のように実行します。

```sh
python3 tests/test_core.py /path/to/patched/pcsx2
python3 tests/test_match.py
```

実機では各 API でまず通常プレイ、表示のみ、記録のみ、両方オンの順に確認します。一時停止中にウィンドウをリサイズし、再描画が発生した場合だけ V の維持と P の増加を確認します。再開・ステート読込・録画・再生・ループを順に試し、区間マーカーと画像を確認します。CSVをオフ→オンにして別ファイルになること、最初のファイルの log_end と lost_total、両方オフで新しいログが増えないことを確認します。実際の比較では設定とゲームの条件を保存し、同じ場面を比較してください。
