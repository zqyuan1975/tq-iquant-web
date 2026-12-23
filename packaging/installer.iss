; 创懿基金量化投资平台 —— Inno Setup 6 安装脚本
; 构建：dist\tq-iquant（Nuitka onedir 产物），先运行 main\build_package.py
; 编译："C:\Users\<用户名>\AppData\Local\Programs\Inno Setup 6\ISCC.exe" packaging\installer.iss

#define AppName "创懿基金量化投资平台"
; 版本号唯一来源：packaging\app-version.iss（build_package.py 也从这里读）
#include "app-version.iss"
; 包名带构建时间戳，便于区分同名不同批次的安装包
#define BuildStamp GetDateTimeString('yyyymmdd-hhnn', '', '')
#define AppPublisher "创懿私募基金"
#define AppExe "tq-iquant.exe"
#define DistDir "..\dist\tq-iquant"
; 随包全量数据暂存目录（由构建前的数据暂存步骤生成；不进 dist\tq-iquant，
; 以保出包断言「data/ 只允许空目录占位」不变）
#define DataPayloadDir "..\dist\data_payload"

[Setup]
; AppId 固定不变：升级安装时沿用同一卸载项，不会出现两个「程序和功能」条目
AppId={{3B0F4A52-9C61-4C7A-8E1D-2F5B7A9C0D31}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName=D:\{#AppName}
; 显式固定 Inno 的默认行为（DisableDirPage 缺省即 auto），行为零变化：
; 全新安装照常显示「选择目标位置」页、可换盘；检测到同一 AppId 已安装（覆盖升级）时
; 自动跳过该页、沿用上次安装目录，避免升级时手误换目录把 data\、config.yaml 甩在旧目录。
; 此处写死为显式声明，防止以后被人改成 no 而拆掉升级保护。
DisableDirPage=auto
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
; 安装到 D:\ 根目录需要管理员权限；程序日常运行不提权。
; 仅隔离安装验证时可用 ISCC /DPrivilegesMode=lowest 编译测试包（正式包保持 admin）。
#ifndef PrivilegesMode
  #define PrivilegesMode "admin"
#endif
PrivilegesRequired={#PrivilegesMode}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist\installer
OutputBaseFilename={#AppName}-{#AppVersion}-{#BuildStamp}-安装程序
SetupIconFile=icon\app.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; 升级安装时若程序在运行，提示关闭
CloseApplications=yes
RestartApplications=no
ShowLanguageDialog=no

[Languages]
; Inno Setup 官方安装包不自带简体中文，语言文件随仓库放在 packaging\lang\（来自官方 issrc 仓库）
Name: "chinesesimplified"; MessagesFile: "lang\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务:"
; 登录自启：用计划任务在用户登录时拉起 `tq-iquant.exe --supervise`（自带自愈父进程：
; 探活 /health、子进程崩溃退避重启）。不用 Windows 服务——服务在会话 0、没有交互桌面，
; 通达信/同花顺的键鼠自动化会失效。
Name: "autostart"; Description: "登录后自动启动并保持运行（内建自愈守护，推荐）"; GroupDescription: "附加任务:"

[Dirs]
Name: "{app}\data"
Name: "{app}\logs"
Name: "{app}\bridge"
Name: "{app}\data\snapshots\pre-upgrade"
Name: "{app}\data\upgrade"
Name: "{app}\data\backup"

[InstallDelete]
; 覆盖安装时清掉上一版内部模块/前端/迁移的残留文件。
; 目的：避免旧 hash chunk、旧模块文件与新版本混用（旧 exe 复用旧 _internal 的典型故障）。
; 只清程序自身产物，data/、logs/、config.yaml、bridge/ 一律不动。
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\alembic"

[Files]
; 主程序与运行期资源（data/、logs/ 内的用户数据不在本清单内，升级不覆盖）
; config.yaml 单独处理（下方 onlyifdoesntexist）：全新安装部署预填 tdx_path 的配置，
; 覆盖升级时保留用户已改过的配置，避免每次升级把 tdx_path / 实盘参数重置。
Source: "{#DistDir}\*"; DestDir: "{app}"; Excludes: "config.yaml"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#DistDir}\config.yaml"; DestDir: "{app}"; Flags: onlyifdoesntexist uninsneveruninstall
; 注意：Inno 的 Excludes 按「文件名」匹配、对子目录同样生效，上面那条 Excludes: "config.yaml"
; 会连 vendor\chan_v12\config.yaml（缠论纪律数值的唯一权威源，vendor 测试要对照它）一起漏掉，
; 因此必须单独补一条把它按原路径部署回去。
Source: "{#DistDir}\vendor\chan_v12\config.yaml"; DestDir: "{app}\vendor\chan_v12"; Flags: ignoreversion
; 桥脚本：必须在 QMT 客户端 Python 3.6.8 / 掘金终端内明文运行，只作为独立文件随包附带
; 只随包 QMT(8790 股票账户) 与 掘金(7801) 两个生产桥；信用账户腿 iquant_bridge_live.py 保留在仓库但不部署
Source: "..\live\bridge\iquant_bridge.py"; DestDir: "{app}\bridge"; Flags: ignoreversion
Source: "..\live\bridge\goldminer_bridge.py"; DestDir: "{app}\bridge"; Flags: ignoreversion
Source: "bridge-deploy.txt"; DestDir: "{app}\bridge"; Flags: ignoreversion
; 数据处置页离线探针：只在安装期解压到临时目录，由旧版 exe 的 --py-subproc 执行，
; 不随程序安装、不落入安装目录。
Source: "db_probe.py"; DestDir: "{tmp}"; Flags: dontcopy
; 随包基础数据覆盖区间清单：数据处置页展示「包内覆盖到 Y」用，不安装到目标目录。
Source: "{#DistDir}\_internal\selection_seed\selection_seed.sqlite3.manifest.json"; DestDir: "{tmp}"; Flags: dontcopy
; 随包全量数据（2026-12-23 封装口径）：dev.db（已清理回测/指数增强/通达信池）、分钟库、
; K 线台账、缠论与指数增强缓存、备份快照、导出物。onlyifdoesntexist：全新安装落到
; {app}\data；覆盖升级绝不覆盖目标机已有数据（沿用安装器「升级保留数据」口径）。
Source: "{#DataPayloadDir}\data\*"; DestDir: "{app}\data"; Flags: onlyifdoesntexist recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{group}\卸载 {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
; runasoriginaluser：以启动安装程序的原用户身份（非提权管理员）首次启动，避免把 data/、config.yaml
; 写进管理员拥有的安装目录，导致后续普通用户运行时无写权限。
Filename: "{app}\{#AppExe}"; Description: "立即启动 {#AppName}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[Code]
const
  { 登录自启计划任务名（安装/升级/卸载都按这个名字增删） }
  SupervisorTaskName = 'TQ-IQuant-Supervisor';
  { 本程序卸载注册表项（AppId 固定，版本号从 DisplayVersion 读） }
  UninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{3B0F4A52-9C61-4C7A-8E1D-2F5B7A9C0D31}_is1';
  { 数据组 id 必须与 main\core\data_groups.py / packaging\db_probe.py 一致 }
  MaxStat = 255;

var
  RemoveData: Boolean;
  DataPage: TWizardPage;
  InfoLabel: TNewStaticText;
  GroupList: TNewCheckListBox;
  LayoutDone: Boolean;
  GroupsBuilt: Boolean;

  InstallRoot: String;
  OldDataRoot: String;
  OldDbPath: String;
  OldExePath: String;
  OldVersion: String;
  OldDbBytes: Integer;
  TableCount: Integer;
  ProbePath: String;
  ManifestPath: String;
  ProbeReady: Boolean;
  StatsLoaded: Boolean;
  MismatchConfirmed: Boolean;

  StatKeys: array[0..MaxStat] of String;
  StatVals: array[0..MaxStat] of String;
  StatCount: Integer;

function LocalAppDataDir(): String;
begin
  Result := ExpandConstant('{localappdata}\{#AppName}');
end;

procedure ExecLogged(const FileName, Params: String);
var
  ResultCode: Integer;
begin
  if Exec(FileName, Params, '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Log('执行: ' + FileName + ' ' + Params + ' -> 退出码 ' + IntToStr(ResultCode))
  else
    Log('执行失败: ' + FileName + ' ' + Params);
end;

{ 创建登录自启任务：登录时以普通权限启动 `tq-iquant.exe --supervise`。
  必须 /RL LIMITED：自愈后端要驱动通达信/同花顺 UI，提权会触发 UIPI 键鼠拦截。 }
procedure CreateSupervisorTask();
begin
  ExecLogged(ExpandConstant('{sys}\schtasks.exe'),
    '/Create /TN "' + SupervisorTaskName + '" /TR "\"' +
    ExpandConstant('{app}\{#AppExe}') + '\" --supervise" /SC ONLOGON /RL LIMITED /F');
end;

procedure DeleteSupervisorTask();
begin
  ExecLogged(ExpandConstant('{sys}\schtasks.exe'),
    '/Delete /TN "' + SupervisorTaskName + '" /F');
end;

{ 结束当前正在运行的该计划任务实例（只杀监督进程；后端子进程由父进程看门狗
  在 5 秒内自行退出，不会留下占端口的孤儿）。 }
procedure StopSupervisorTask();
begin
  ExecLogged(ExpandConstant('{sys}\schtasks.exe'),
    '/End /TN "' + SupervisorTaskName + '"');
end;

{ 是否有本程序进程在跑（tasklist 过滤镜像名；无匹配时输出不含镜像名） }
function AppProcessesRunning(): Boolean;
var
  ProbeFile: String;
  // Inno Setup 6 的 LoadStringFromFile 第二参数签名是 AnsiString，传 String 会 Type mismatch
  Content: AnsiString;
  ResultCode: Integer;
begin
  Result := False;
  ProbeFile := ExpandConstant('{tmp}\tq-iquant-probe.txt');
  DeleteFile(ProbeFile);
  Exec(ExpandConstant('{cmd}'),
    '/c tasklist /FI "IMAGENAME eq {#AppExe}" /NH > "' + ProbeFile + '"',
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  if FileExists(ProbeFile) then
  begin
    if LoadStringFromFile(ProbeFile, Content) then
      Result := Pos(Lowercase('{#AppExe}'), Lowercase(Content)) > 0;
    DeleteFile(ProbeFile);
  end;
end;

{ ---------------------------------------------------------------- 数据根探测 }
procedure SetOldRoot(const Root: String);
begin
  OldDataRoot := Root;
  OldDbPath := Root + '\data\dev.db';
  OldExePath := Root + '\tq-iquant.exe';
end;

{ 旧程序是否存在：安装目录里的 exe / build-info.json / data\dev.db 任一命中 }
function OldProgramPresent(): Boolean;
begin
  Result := FileExists(InstallRoot + '\{#AppExe}')
    or FileExists(InstallRoot + '\build-info.json')
    or FileExists(InstallRoot + '\data\dev.db');
end;

{ 依次探测三个候选数据根：TQ_APP_ROOT → 安装目录 → LOCALAPPDATA 下的本程序目录。
  只认确实存在 data\dev.db 的目录，绝不取空目录。 }
function DetectOldInstall(): Boolean;
var
  EnvRoot: String;
begin
  Result := False;
  OldDataRoot := '';
  OldDbPath := '';
  OldExePath := '';
  InstallRoot := ExpandConstant('{app}');

  EnvRoot := GetEnv('TQ_APP_ROOT');
  if (EnvRoot <> '') and FileExists(AddBackslash(EnvRoot) + 'data\dev.db') then
  begin
    SetOldRoot(RemoveBackslashUnlessRoot(EnvRoot));
    Result := True;
    Exit;
  end;

  if FileExists(InstallRoot + '\data\dev.db') then
  begin
    SetOldRoot(RemoveBackslashUnlessRoot(InstallRoot));
    Result := True;
    Exit;
  end;

  if FileExists(LocalAppDataDir() + '\data\dev.db') then
  begin
    SetOldRoot(LocalAppDataDir());
    Result := True;
    Exit;
  end;
end;

function ReadBuildInfoVersion(const Root: String): String;
var
  Content: AnsiString;
  S: String;
  P1, P2, P3: Integer;
begin
  Result := '';
  if not FileExists(Root + '\build-info.json') then
    Exit;
  if not LoadStringFromFile(Root + '\build-info.json', Content) then
    Exit;
  S := String(Content);
  P1 := Pos('"app_version"', S);
  if P1 = 0 then
    Exit;
  P2 := P1 + Length('"app_version"');
  while (P2 <= Length(S)) and (S[P2] <> '"') do
    Inc(P2);
  Inc(P2);
  P3 := P2;
  while (P3 <= Length(S)) and (S[P3] <> '"') do
    Inc(P3);
  Result := Copy(S, P2, P3 - P2);
end;

function ReadOldVersion(const Root: String): String;
var
  V: String;
begin
  Result := '';
  if RegQueryStringValue(HKLM, UninstallKey, 'DisplayVersion', V) then
    Result := V
  else if RegQueryStringValue(HKCU, UninstallKey, 'DisplayVersion', V) then
    Result := V;
  if Result = '' then
    Result := ReadBuildInfoVersion(Root);
  if Result = '' then
    Result := '未知';
end;

{ ---------------------------------------------------------------- 探针执行 }
function PrepareProbe(): Boolean;
begin
  Result := ProbeReady;
  if Result then
    Exit;
  try
    ExtractTemporaryFile('db_probe.py');
    ProbePath := ExpandConstant('{tmp}\db_probe.py');
    ProbeReady := FileExists(ProbePath);
    try
      ExtractTemporaryFile('selection_seed.sqlite3.manifest.json');
      ManifestPath := ExpandConstant('{tmp}\selection_seed.sqlite3.manifest.json');
    except
      ManifestPath := '';
    end;
  except
    ProbeReady := False;
  end;
  Result := ProbeReady;
end;

function RunDbProbe(const Args, OutFile: String): Boolean;
var
  ResultCode: Integer;
begin
  Result := False;
  if not PrepareProbe() then
  begin
    Log('数据处置：探针解压失败，无法读取旧库');
    Exit;
  end;
  if not FileExists(OldExePath) then
  begin
    Log('数据处置：旧版 exe 不存在，无法读取旧库：' + OldExePath);
    Exit;
  end;
  DeleteFile(OutFile);
  if Exec(OldExePath, '--py-subproc "' + ProbePath + '" ' + Args, OldDataRoot,
          SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Result := (ResultCode = 0) and FileExists(OutFile)
  else
    Result := False;
  if not Result then
    Log('数据处置：探针执行失败（退出码 ' + IntToStr(ResultCode) + '）');
end;

procedure ResetStats();
begin
  StatCount := 0;
end;

procedure ParseStatsText(const Text: String);
var
  Rest, Line, Key, Value: String;
  P: Integer;
begin
  Rest := Text;
  while Rest <> '' do
  begin
    P := Pos(#10, Rest);
    if P = 0 then
    begin
      Line := Rest;
      Rest := '';
    end
    else
    begin
      Line := Copy(Rest, 1, P - 1);
      Rest := Copy(Rest, P + 1, Length(Rest));
    end;
    while (Length(Line) > 0) and ((Line[Length(Line)] = #13) or (Line[Length(Line)] = ' ')) do
      SetLength(Line, Length(Line) - 1);
    P := Pos('=', Line);
    if (P > 1) and (StatCount <= MaxStat) then
    begin
      Key := Copy(Line, 1, P - 1);
      Value := Copy(Line, P + 1, Length(Line));
      StatKeys[StatCount] := Key;
      StatVals[StatCount] := Value;
      StatCount := StatCount + 1;
    end;
  end;
end;

function Stat(const Key: String): String;
var
  I: Integer;
begin
  Result := '';
  for I := 0 to StatCount - 1 do
    if StatKeys[I] = Key then
    begin
      Result := StatVals[I];
      Exit;
    end;
end;

function StatInt(const Key: String; Default: Integer): Integer;
begin
  Result := StrToIntDef(Stat(Key), Default);
end;

function HumanSize(Bytes: Integer): String;
begin
  if Bytes <= 0 then
    Result := '—'
  else if Bytes >= 1073741824 then
    Result := IntToStr(Bytes div 1073741824) + '.' +
      IntToStr((Bytes mod 1073741824) div 107374182) + ' GB'
  else if Bytes >= 1048576 then
    Result := IntToStr(Bytes div 1048576) + '.' +
      IntToStr((Bytes mod 1048576) div 104858) + ' MB'
  else
    Result := IntToStr(Bytes div 1024) + ' KB';
end;

function RowText(const Gid, TableName, Caption: String): String;
begin
  Result := Caption + ' ' + Stat('group.' + Gid + '.' + TableName);
end;

function OldAsOf(const Gid: String): String;
begin
  Result := Stat('old.' + Gid + '.as_of');
end;

function PkgAsOf(const Gid: String): String;
begin
  Result := Stat('package.' + Gid + '.as_of');
end;

function Covered(const Value: String): String;
begin
  if Value = '' then
    Result := '无'
  else
    Result := Value;
end;

function GroupIndex(const Gid: String): Integer;
begin
  if Gid = 'live' then Result := 0
  else if Gid = 'live_deps' then Result := 1
  else if Gid = 'backtest' then Result := 2
  else if Gid = 'selection' then Result := 3
  else if Gid = 'chan' then Result := 4
  else if Gid = 'market' then Result := 5
  else Result := 6;
end;

function GroupIsChecked(const Gid: String): Boolean;
begin
  Result := (GroupList <> nil) and GroupList.Checked[GroupIndex(Gid)];
end;

function DecisionText(const Gid: String): String;
var
  OldA, PkgA: String;
begin
  if not GroupIsChecked(Gid) then
  begin
    if Gid = 'config' then
      Result := '未勾选：旧配置归档，部署模板'
    else
      Result := '未勾选：不保留（首启清空对应表；包内数据不覆盖）';
    Exit;
  end;
  if Gid = 'config' then
  begin
    Result := '本次使用：旧配置（敏感项留空待重填）';
    Exit;
  end;
  OldA := OldAsOf(Gid);
  PkgA := PkgAsOf(Gid);
  if PkgA = '' then
    Result := '本次使用：旧安装（包内无该组数据）'
  else if OldA = '' then
    Result := '本次使用：包内数据'
  else if CompareText(OldA, PkgA) >= 0 then
    Result := '本次使用：旧安装（不早于包内，跳过复制）'
  else
    Result := '本次使用：包内补缺口（仅补 ' + OldA + ' 之后）';
end;

function CoverageText(const Gid: String): String;
begin
  Result := '旧安装覆盖到 ' + Covered(OldAsOf(Gid))
    + ' / 包内覆盖到 ' + Covered(PkgAsOf(Gid)) + '｜' + DecisionText(Gid);
end;

function SourceLabel(const Gid: String): String;
var
  OldA, PkgA: String;
begin
  { 这里不能读 GroupList.Checked：子项在 AddCheckBox 求值时该行还没进列表，
    读 Checked[i] 会抛 "List index out of bounds / TList is empty"。
    子项是静态文本，描述「若保留这组，数据来自哪」；是否保留由勾选框本身体现。
    文案刻意压缩：列表单行宽度有限，用长句会被右侧裁掉。 }
  if Gid = 'config' then
  begin
    Result := '旧配置';
    Exit;
  end;
  OldA := OldAsOf(Gid);
  PkgA := PkgAsOf(Gid);
  if PkgA = '' then
    Result := '旧安装'
  else if OldA = '' then
    Result := '包内'
  else if CompareText(OldA, PkgA) >= 0 then
    Result := '旧安装'
  else
    Result := '包内补缺';
end;

function GroupSubItem(const Gid: String): String;
var
  Counts, SizeText, Src: String;
begin
  { 子项只放一行紧凑信息：关键表行数 · 体积 · 保留时数据来源。
    注意：TNewCheckListBox 的子项列偏移很小（会把组名截断成两个字），所以这里
    返回的文本由调用方拼进主文本，不再放进 SubItem 列。 }
  if Gid = 'live' then
    Counts := '会话' + Stat('group.live.live_sessions')
      + ' 成交' + Stat('group.live.live_trades')
      + ' 快照' + Stat('group.live.live_account_snapshots')
      + ' 对账' + Stat('group.live.live_reconciliation_reports')
  else if Gid = 'live_deps' then
    Counts := '组合策略' + Stat('group.live_deps.portfolio_strategies')
      + ' 策略' + Stat('group.live_deps.strategies')
      + ' 股票池' + Stat('group.live_deps.stock_pools')
      + ' 成分' + Stat('group.live_deps.stock_pool_stocks')
  else if Gid = 'backtest' then
    Counts := '回测' + Stat('group.backtest.backtest_records')
      + ' 成交' + Stat('group.backtest.backtest_trades')
  else if Gid = 'selection' then
    Counts := '方案' + Stat('group.selection.selection_schemes')
      + ' 快照' + Stat('group.selection.selection_snapshots')
      + ' 宽表' + Stat('group.selection.selection_wh_daily')
  else if Gid = 'chan' then
    Counts := '命令单' + Stat('group.chan.chan_order_sheet')
      + ' 行业' + Stat('group.chan.board_industries')
  else
    Counts := '';

  SizeText := HumanSize(StatInt('group.' + Gid + '.size', 0));
  Src := SourceLabel(Gid);
  if Gid = 'config' then
    Result := Src
  else if Counts <> '' then
    Result := Counts + ' ｜ ' + SizeText + ' ｜ ' + Src
  else
    Result := SizeText + ' ｜ ' + Src;
end;

function CoverageLine(const Gid, Caption: String): String;
begin
  if Gid = 'config' then
    Result := Caption + '：— / — → ' + SourceLabel(Gid)
  else
    Result := Caption + '：旧 ' + Covered(OldAsOf(Gid))
      + ' / 包 ' + Covered(PkgAsOf(Gid)) + ' → ' + SourceLabel(Gid);
end;

procedure LayoutDataPage();
begin
  if DataPage = nil then
    Exit;
  if LayoutDone then
    Exit;
  LayoutDone := True;
  InfoLabel.Parent := DataPage.Surface;
  InfoLabel.Left := 0;
  InfoLabel.Top := 0;
  InfoLabel.Width := DataPage.SurfaceWidth;
  { 说明区最多 3 行（版本/体积/表数 + 可选提示）；固定 140 会被折行文字撑破、
    压到下面的勾选列表上。这里按行数给高度，列表从其后 6px 起排。 }
  InfoLabel.Height := 62;
  InfoLabel.Font.Size := 9;
  InfoLabel.WordWrap := True;
  InfoLabel.AutoSize := False;

  GroupList.Parent := DataPage.Surface;
  GroupList.Left := 0;
  GroupList.Top := InfoLabel.Height + 6;
  GroupList.Width := DataPage.SurfaceWidth;
  GroupList.Font.Size := 8;
  if DataPage.SurfaceHeight - GroupList.Top > 120 then
    GroupList.Height := DataPage.SurfaceHeight - GroupList.Top
  else
    GroupList.Height := 140;
end;

procedure GroupListClick(Sender: TObject);
begin
  { 勾选实盘交易数据时，依赖组必须保留：用户试图取消则恢复并说明原因 }
  if GroupList.Checked[0] and (not GroupList.Checked[1]) then
  begin
    GroupList.Checked[1] := True;
    MsgBox('「实盘依赖基础配置」包含组合策略、策略、公式与股票池，'
      + '实盘恢复依赖这些数据，已自动保留。', mbInformation, MB_OK);
  end;
end;

procedure BuildGroupList();
begin
  if GroupsBuilt then
    Exit;
  { 组名与明细拼成一条主文本：TNewCheckListBox 的子项列偏移极小，会把组名
    截断成前两个字（2026-12-04 实机截图证实），所以 SubItem 一律留空。 }
  GroupList.AddCheckBox('实盘交易数据     ' + GroupSubItem('live'), '', 0, True, True, False, False, nil);
  GroupList.AddCheckBox('实盘依赖基础配置  ' + GroupSubItem('live_deps'), '', 0, True, True, False, False, nil);
  GroupList.AddCheckBox('回测与策略       ' + GroupSubItem('backtest'), '', 0, False, True, False, False, nil);
  GroupList.AddCheckBox('条件选股历史     ' + GroupSubItem('selection'), '', 0, False, True, False, False, nil);
  GroupList.AddCheckBox('缠论与行业指数   ' + GroupSubItem('chan'), '', 0, False, True, False, False, nil);
  GroupList.AddCheckBox('行情数据         ' + GroupSubItem('market'), '', 0, False, True, False, False, nil);
  GroupList.AddCheckBox('配置             ' + GroupSubItem('config'), '', 0, True, True, False, False, nil);
  GroupsBuilt := True;
end;

procedure LoadDbStats();
var
  OutFile: String;
  Content: AnsiString;
begin
  StatsLoaded := False;
  OldDbBytes := 0;
  TableCount := 0;
  ResetStats();
  OutFile := ExpandConstant('{tmp}\tq-db-stats.txt');
  if RunDbProbe('stats "' + OldDbPath + '" "' + OldDataRoot + '" "' + ManifestPath + '" "' + OutFile + '"', OutFile) then
  begin
    if LoadStringFromFile(OutFile, Content) then
    begin
      ParseStatsText(String(Content));
      StatsLoaded := True;
      OldDbBytes := StatInt('db_bytes', 0);
      TableCount := StatInt('table_count', 0);
    end;
  end;
end;

procedure RefreshDataPage();
var
  Info: String;
begin
  LayoutDataPage();
  if not DetectOldInstall() then
    Exit;
  OldVersion := ReadOldVersion(OldDataRoot);
  LoadDbStats();
  BuildGroupList();

  { 说明区只放两行短句：长路径会折行、把文字顶到勾选列表上（实机截图证实）。
    具体路径写在安装日志里，页面上只给版本、库体积、表数这类短信息。 }
  Info := '旧版本 ' + OldVersion + '　旧库 ' + HumanSize(OldDbBytes)
    + '　' + IntToStr(TableCount) + ' 张表';
  if not StatsLoaded then
    Info := Info + #13#10 + '提示：旧版 exe 无法离线读取数据库，行数与体积显示为 —，快照与迁移仍会执行。'
  else
    Info := Info + '　（保留的组会先做升级前快照）';
  if Lowercase(RemoveBackslashUnlessRoot(OldDataRoot)) <> Lowercase(RemoveBackslashUnlessRoot(InstallRoot)) then
  begin
    Info := Info + #13#10
      + '注意：旧数据不在安装目录下，确认后会先把 data\ 复制到安装目录。';
    MismatchConfirmed := False;
  end
  else
    MismatchConfirmed := True;

  InfoLabel.Caption := Info;
end;

{ ---------------------------------------------------------------- 向导事件 }
procedure InitializeWizard();
begin
  DataPage := CreateCustomPage(wpSelectDir, '数据处置', '检测到旧版数据，请勾选需要保留的数据组；未勾选的组在首启迁移后清空（不删表、不删库）。');
  InfoLabel := TNewStaticText.Create(DataPage);
  GroupList := TNewCheckListBox.Create(DataPage);
  GroupList.OnClickCheck := @GroupListClick;
  LayoutDone := False;
  ProbeReady := False;
  StatsLoaded := False;
  MismatchConfirmed := True;
  { 此处绝不能展开 app 常量：Inno 的 app 常量在 InitializeWizard 阶段尚未初始化
    （DisableDirPage=auto 命中跳过目录页时必然报 "An attempt was made to expand
    the 'app' constant before it was initialized" 并中止安装，2026-12-03 实机事故）。
    旧安装探测统一延后到 ShouldSkipPage / CurPageChanged / PrepareToInstall：
    这三个阶段 app 已可用。清单也照旧在读到旧库统计后再建
    （静默安装走 PrepareToInstall 里补建），这样每组能显示体积与关键表行数。 }
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  if (DataPage <> nil) and (PageID = DataPage.ID) then
    Result := not DetectOldInstall();
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (DataPage <> nil) and (CurPageID = DataPage.ID) then
    RefreshDataPage();
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if (DataPage <> nil) and (CurPageID = DataPage.ID) and DetectOldInstall() then
  begin
    if (Lowercase(RemoveBackslashUnlessRoot(OldDataRoot)) <> Lowercase(RemoveBackslashUnlessRoot(InstallRoot)))
       and (not MismatchConfirmed) then
    begin
      Result := False;
      if MsgBox('旧数据实际位于：' + #13#10 + OldDataRoot + #13#10#13#10
        + '安装目录：' + #13#10 + InstallRoot + #13#10#13#10
        + '确认使用上述旧数据继续安装吗？' + #13#10
        + '（安装器会把该目录的 data\ 与 config.yaml 复制到安装目录，程序从安装目录使用这批数据；'
        + '若取消，请先手工核对旧版实际数据根。）',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON1) = IDYES then
      begin
        MismatchConfirmed := True;
        Result := True;
      end;
    end;
  end;
end;

{ 复制旧数据根的 data\ 到安装目录（排除 runtime 锁文件），robocopy 退出码 <8 视为成功 }
function CopyOldDataRoot(const SourceRoot: String): Boolean;
var
  ResultCode: Integer;
  Cmd: String;
begin
  Result := False;
  Cmd := '/c robocopy "' + SourceRoot + '\data" "' + InstallRoot + '\data" /E /R:2 /W:2'
    + ' /XD "' + SourceRoot + '\data\runtime" > nul';
  if Exec(ExpandConstant('{cmd}'), Cmd, '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    Log('复制旧数据根：robocopy 退出码 ' + IntToStr(ResultCode));
    Result := ResultCode < 8;
  end;
end;

function SelectedGroups(): String;
var
  I: Integer;
  Ids: array[0..6] of String;
begin
  Ids[0] := 'live';
  Ids[1] := 'live_deps';
  Ids[2] := 'backtest';
  Ids[3] := 'selection';
  Ids[4] := 'chan';
  Ids[5] := 'market';
  Ids[6] := 'config';
  Result := '';
  for I := 0 to 6 do
    if GroupList.Checked[I] then
    begin
      if Result <> '' then
        Result := Result + ',';
      Result := Result + Ids[I];
    end;
  { 双保险：勾选实盘但依赖组意外未勾时，后端 normalize_groups 也会补齐 }
  if GroupList.Checked[0] and (Pos('live_deps', Result) = 0) then
  begin
    if Result <> '' then
      Result := Result + ',';
    Result := Result + 'live_deps';
  end;
end;

function CheckedConfig(): Boolean;
begin
  Result := (GroupList <> nil) and GroupList.Checked[6];
end;

function Hex4(Value: Integer): String;
var
  Digits: String;
begin
  Digits := '0123456789abcdef';
  Result := Copy(Digits, ((Value shr 12) and 15) + 1, 1)
    + Copy(Digits, ((Value shr 8) and 15) + 1, 1)
    + Copy(Digits, ((Value shr 4) and 15) + 1, 1)
    + Copy(Digits, (Value and 15) + 1, 1);
end;

function JsonEsc(const S: String): String;
var
  I, Code: Integer;
begin
  { Inno 6 的 SaveStringToFile 只收 AnsiString（会按系统代码页落盘），
    写中文路径会变成 GBK 字节，而后端 base_data.py 按 UTF-8 读，
    UnicodeDecodeError 被静默吞掉后整份清单会被覆盖掉（2026-12-04 实测）。
    Inno 没有 UTF-8 写入 API，所以这里把非 ASCII 字符全部转成 \uXXXX：
    落盘字节纯 ASCII，无论按哪种编码读都一致。 }
  Result := '';
  for I := 1 to Length(S) do
  begin
    Code := Ord(S[I]);
    if S[I] = '\' then
      Result := Result + '\\'
    else if S[I] = '"' then
      Result := Result + '\"'
    else if (Code < 32) or (Code > 126) then
      Result := Result + '\u' + Hex4(Code)
    else
      Result := Result + S[I];
  end;
end;

function SourceCode(const Gid: String): String;
var
  OldA, PkgA: String;
begin
  if not GroupIsChecked(Gid) then
  begin
    Result := 'not_selected';
    Exit;
  end;
  if Gid = 'config' then
  begin
    Result := 'old_install';
    Exit;
  end;
  OldA := OldAsOf(Gid);
  PkgA := PkgAsOf(Gid);
  if PkgA = '' then
    Result := 'old_install'
  else if OldA = '' then
    Result := 'package'
  else if CompareText(OldA, PkgA) >= 0 then
    Result := 'old_install'
  else
    Result := 'package_gap';
end;

function BoolStr(const Value: Boolean): String;
begin
  if Value then Result := 'true' else Result := 'false';
end;

procedure WriteInstallManifest(const Stamp, SnapDir, OldRoot: String);
var
  Lines: String;
  I: Integer;
  Ids: array[0..6] of String;
  Labels: array[0..6] of String;
begin
  Ids[0] := 'live'; Ids[1] := 'live_deps'; Ids[2] := 'backtest';
  Ids[3] := 'selection'; Ids[4] := 'chan'; Ids[5] := 'market'; Ids[6] := 'config';
  Labels[0] := 'live_trading'; Labels[1] := 'live_dependencies';
  Labels[2] := 'backtest_strategy'; Labels[3] := 'selection_history';
  Labels[4] := 'chan_board'; Labels[5] := 'market_data'; Labels[6] := 'config';
  Lines := '{' + #13#10
    + '  "app_version": "' + JsonEsc(OldVersion) + '",' + #13#10
    + '  "installed_at": "' + JsonEsc(Stamp) + '",' + #13#10
    + '  "install_root": "' + JsonEsc(InstallRoot) + '",' + #13#10
    + '  "data_root": "' + JsonEsc(InstallRoot) + '",' + #13#10
    + '  "old_data_root": "' + JsonEsc(OldRoot) + '",' + #13#10
    + '  "dev_db": {"path": "' + JsonEsc(OldDbPath) + '", "bytes": '
    + IntToStr(OldDbBytes) + '},' + #13#10
    + '  "snapshot_dir": "' + JsonEsc(SnapDir) + '",' + #13#10
    + '  "package_seed": {"file": "' + JsonEsc(Stat('package.source'))
    + '", "bytes": ' + IntToStr(StatInt('package.bytes', 0))
    + ', "tables": ' + IntToStr(StatInt('package.tables', 0))
    + ', "as_of": "' + JsonEsc(Stat('package.selection.as_of')) + '"},' + #13#10
    + '  "groups": [' + #13#10;
  for I := 0 to 6 do
  begin
    Lines := Lines + '    {"id": "' + Ids[I] + '", "label": "' + Labels[I]
      + '", "checked": ' + BoolStr(GroupIsChecked(Ids[I]))
      + ', "old_as_of": "' + JsonEsc(OldAsOf(Ids[I]))
      + '", "package_as_of": "' + JsonEsc(PkgAsOf(Ids[I]))
      + '", "source": "' + SourceCode(Ids[I]) + '"}';
    if I < 6 then
      Lines := Lines + ',';
    Lines := Lines + #13#10;
  end;
  Lines := Lines + '  ]' + #13#10 + '}' + #13#10;
  if SaveStringToFile(InstallRoot + '\install-manifest.json', Lines, False) then
    Log('已写入 install-manifest.json（数据组来源与覆盖区间）')
  else
    Log('写入 install-manifest.json 失败');
end;

{ 升级安装：已有 data 目录时提示会保留（不删除、不覆盖） }
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  SourceRoot, SnapDir, MarkerPath, OutFile, BackupDir, Stamp: String;
  Suffix: String;
  I, ResultCode: Integer;
  Groups: String;
begin
  Result := '';
  InstallRoot := ExpandConstant('{app}');
  if DirExists(InstallRoot + '\data') then
    Log('检测到已有数据目录，升级安装将保留用户数据');
  { 先停自愈监督进程：旧 exe 被占用会导致文件替换失败；等子进程随父退出释放端口 }
  if AppProcessesRunning() then
  begin
    StopSupervisorTask();
    Sleep(6000);
  end;

  if not DetectOldInstall() then
  begin
    Log('数据处置：未检测到旧数据库，按全新安装处理');
    Exit;
  end;

  { 静默安装跳过自定义页，这里补读版本与覆盖统计，保证 install-manifest.json 完整 }
  if OldVersion = '' then
    OldVersion := ReadOldVersion(OldDataRoot);
  if not StatsLoaded then
    LoadDbStats();
  BuildGroupList();

  Stamp := GetDateTimeString('yyyymmdd-hhnnss', '-', ':');
  SourceRoot := OldDataRoot;

  { 数据根与安装目录不一致：先复制到安装目录，新版才不会对着空数据根建库 }
  if Lowercase(RemoveBackslashUnlessRoot(SourceRoot)) <> Lowercase(RemoveBackslashUnlessRoot(InstallRoot)) then
  begin
    Log('数据处置：旧数据根 ' + SourceRoot + ' 与安装目录不一致，先复制 data\');
    if not CopyOldDataRoot(SourceRoot) then
    begin
      Result := '复制旧数据根失败（robocopy 退出码 >= 8）：' + SourceRoot
        + #13#10 + '安装已中止，未修改旧数据。';
      Exit;
    end;
    if CheckedConfig() and (not FileExists(InstallRoot + '\config.yaml'))
       and FileExists(SourceRoot + '\config.yaml') then
      FileCopy(SourceRoot + '\config.yaml', InstallRoot + '\config.yaml', False);
    SetOldRoot(RemoveBackslashUnlessRoot(InstallRoot));
  end;

  BackupDir := InstallRoot + '\data\backup\install-' + Stamp;
  if not CheckedConfig() then
  begin
    { 未勾选配置：旧 config.yaml 归档（不删除），[Files] 随后部署模板 }
    ForceDirectories(BackupDir);
    if FileExists(InstallRoot + '\config.yaml') then
    begin
      if not RenameFile(InstallRoot + '\config.yaml', BackupDir + '\config.yaml') then
      begin
        Result := '无法归档旧配置文件：' + InstallRoot + '\config.yaml'
          + #13#10 + '安装已中止。';
        Exit;
      end;
    end;
  end;

  Groups := SelectedGroups();
  SnapDir := InstallRoot + '\data\snapshots\pre-upgrade';
  MarkerPath := InstallRoot + '\data\upgrade\pending.json';
  ForceDirectories(SnapDir);
  ForceDirectories(InstallRoot + '\data\upgrade');
  OutFile := ExpandConstant('{tmp}\tq-db-preserve.txt');
  Log('数据处置：保留组=[' + Groups + '] 快照=' + SnapDir);
  if not RunDbProbe('preserve "' + OldDbPath + '" "' + InstallRoot + '" "'
       + SnapDir + '" "' + MarkerPath + '" 5 "' + OldVersion + '" "'
       + Groups + '" "' + Stamp + '" "' + OutFile + '"', OutFile) then
  begin
    Result := '无法创建升级前数据库快照（VACUUM INTO）。' + #13#10
      + '为避免在无法回滚的情况下覆盖程序文件，安装已中止，旧数据未被修改。' + #13#10
      + '请确认程序已完全退出、磁盘有足够空间后重试。';
    Exit;
  end;
  WriteInstallManifest(Stamp, SnapDir, SourceRoot);
end;

{ 卸载时询问是否删除数据目录；默认保留 }
function InitializeUninstall(): Boolean;
var
  Msg: String;
begin
  Result := True;
  RemoveData := False;
  Msg := '是否同时删除数据目录（数据库、配置、日志、交割文件）？' + #13#10#13#10 +
         '选择「否」将保留数据，便于将来重新安装后继续使用。';
  if DirExists(ExpandConstant('{app}\data')) or DirExists(LocalAppDataDir()) then
  begin
    if MsgBox(Msg, mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      RemoveData := True;
  end;
end;

{ 安装收尾：按向导勾选创建/删除登录自启任务 }
procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    if WizardIsTaskSelected('autostart') then
      CreateSupervisorTask()
    else
      DeleteSupervisorTask();
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
  begin
    { 卸载前先停监督进程，避免 exe 被占用导致文件删不掉 }
    if AppProcessesRunning() then
    begin
      StopSupervisorTask();
      Sleep(6000);
    end;
  end
  else if CurUninstallStep = usPostUninstall then
  begin
    DeleteSupervisorTask();
    if RemoveData then
    begin
      DelTree(ExpandConstant('{app}\data'), True, True, True);
      DelTree(ExpandConstant('{app}\logs'), True, True, True);
      DelTree(ExpandConstant('{app}\config.yaml'), True, True, True);
      { 安装目录不可写时程序会回落到 %LOCALAPPDATA%\{#AppName} 存数据 }
      DelTree(LocalAppDataDir(), True, True, True);
    end;
  end;
end;
