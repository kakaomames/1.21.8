import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

MANIFEST_URL = "https://launchermeta.mojang.com/mc/game/version_manifest.json"


def mission_log(level: str, message: str) -> None:
    """探検ログ出力"""
    print(f"[{level}] {message}", flush=True)


def detect_script_base_dir() -> Path:
    """呼び出し元のカレントディレクトリに関わらず、このスクリプト自身の配置ディレクトリを返す"""
    raw_file = Path(__file__)
    resolved_file = raw_file.resolve()
    base_dir = resolved_file.parent
    mission_log(
        "SCRIPT_LOC",
        f"__file__={raw_file} / resolved={resolved_file} / script_dir={base_dir} / cwd={Path.cwd()}",
    )
    return base_dir


def resolve_java_executable(jdk_version: str | None) -> str:
    """指定されたJDKバージョン（例: '26'）に対応する java 実行パスを解決する"""
    if not jdk_version:
        java_home = os.environ.get("JAVA_HOME")
        if java_home:
            candidate = Path(java_home) / "bin" / ("java.exe" if os.name == "nt" else "java")
            if candidate.exists():
                mission_log("JDK_RESOLVE", f"JAVA_HOME から java を検出 -> {candidate}")
                return str(candidate)
        mission_log("JDK_RESOLVE", "JDK指定なし -> PATH上の既定 'java' を使用")
        return "java"

    target_ver = jdk_version.strip()
    mission_log("JDK_RESOLVE", f"指定JDKバージョン '{target_ver}' の検索を開始！")

    env_keys = [
        f"JAVA_HOME_{target_ver}",
        f"JDK{target_ver}_HOME",
        f"JDK_{target_ver}_HOME",
    ]
    for key in env_keys:
        val = os.environ.get(key)
        if val:
            exe = Path(val) / "bin" / ("java.exe" if os.name == "nt" else "java")
            if exe.exists():
                mission_log("JDK_FOUND", f"環境変数 {key} から JDK {target_ver} を発見 -> {exe}")
                return str(exe)

    exe_name = "java.exe" if os.name == "nt" else "java"

    jvm_root = Path("/usr/lib/jvm")
    direct_candidates: list[Path] = [
        jvm_root / f"java-{target_ver}-openjdk" / "bin" / exe_name,
        jvm_root / f"java-{target_ver}-openjdk-amd64" / "bin" / exe_name,
        jvm_root / f"java-{target_ver}-openjdk-arm64" / "bin" / exe_name,
    ]
    if jvm_root.exists():
        try:
            for glob_path in sorted(jvm_root.glob(f"java-{target_ver}-openjdk*")):
                direct_candidates.append(glob_path / "bin" / exe_name)
        except OSError as e:
            mission_log("JDK_WARN", f"/usr/lib/jvm glob走査スキップ: {e}")

    for candidate in direct_candidates:
        if candidate.exists():
            mission_log("JDK_FOUND", f"OpenJDKダイレクト候補で JDK {target_ver} を発見 -> {candidate}")
            return str(candidate)

    home_dir = Path.home()
    search_roots: list[Path] = [
        jvm_root,
        Path("/usr/java"),
        Path("/opt/java"),
        Path("/opt"),
        home_dir / ".sdkman" / "candidates" / "java",
        home_dir / ".jdks",
        home_dir / "jdks",
    ]
    if os.name == "nt":
        for env_pf in ("ProgramFiles", "ProgramFiles(x86)"):
            pf = os.environ.get(env_pf)
            if pf:
                search_roots.append(Path(pf) / "Java")
                search_roots.append(Path(pf) / "Eclipse Adoptium")
                search_roots.append(Path(pf) / "Microsoft")

    ver_pattern = re.compile(rf"(^|[^0-9]){re.escape(target_ver)}([^0-9]|$)")

    for root in search_roots:
        if not root.exists():
            continue
        try:
            for entry in sorted(root.iterdir()):
                if not entry.is_dir():
                    continue
                if ver_pattern.search(entry.name):
                    candidate = entry / "bin" / exe_name
                    if candidate.exists():
                        mission_log("JDK_FOUND", f"ディレクトリ探索で JDK {target_ver} を発見 -> {candidate}")
                        return str(candidate)
        except OSError as e:
            mission_log("JDK_WARN", f"ディレクトリ走査スキップ ({root}): {e}")

    mission_log(
        "JDK_MISS",
        f"指定された JDK {target_ver} の専用バイナリが見つかりませんでした。既定 'java' にフォールバックします。",
    )
    try:
        ver_proc = subprocess.run(
            ["java", "-version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        first_line = (ver_proc.stderr or ver_proc.stdout or "").splitlines()
        summary = first_line[0] if first_line else "不明"
        mission_log("JDK_INFO", f"既定 java のバージョン出力 -> {summary}")
    except Exception as e:
        mission_log("JDK_WARN", f"既定 java のバージョン確認失敗: {e}")

    return "java"


def fetch_json(url: str) -> dict:
    """URLからJSONを取得してパースする"""
    mission_log("NET", f"GET {url}")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "GeminiProgrammingCorps-JE-CLI/1.6"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8")
    parsed = json.loads(raw)
    mission_log("PARSE", f"JSON解析完了 ({url})")
    return parsed


def verify_sha1(file_path: Path, expected_sha1: str | None) -> bool:
    """ローカルファイルのSHA1ハッシュを検証する"""
    if not file_path.exists():
        return False
    if not expected_sha1:
        return True
    h = hashlib.sha1()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    actual = h.hexdigest()
    matched = actual.lower() == expected_sha1.lower()
    if not matched:
        mission_log(
            "WARN",
            f"SHA1不一致: {file_path.name} (期待={expected_sha1[:8]}..., 実際={actual[:8]}...)",
        )
    return matched


def download_file(
    url: str,
    dest_path: Path,
    sha1: str | None = None,
    force_update: bool = False,
) -> Path:
    """ファイルをダウンロードし、必要に応じてSHA1検証または強制更新を行う"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if not force_update and verify_sha1(dest_path, sha1):
        return dest_path

    reason = "force_update=True" if force_update else "未DLまたはSHA1不一致"
    mission_log("DL", f"ダウンロード開始 ({reason}): {url} -> {dest_path}")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "GeminiProgrammingCorps-JE-CLI/1.6"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read()

    tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
    with tmp_path.open("wb") as f:
        f.write(data)
    tmp_path.replace(dest_path)

    if sha1 and not verify_sha1(dest_path, sha1):
        raise RuntimeError(f"SHA1検証失敗: {dest_path}")

    mission_log("SAVED", f"保存完了 ({len(data)} bytes): {dest_path}")
    return dest_path


def detect_os_name() -> str:
    """Mojangルール用のOS名を判定する"""
    sys_name = platform.system().lower()
    if "linux" in sys_name:
        os_name = "linux"
    elif "darwin" in sys_name or "mac" in sys_name:
        os_name = "osx"
    elif "windows" in sys_name:
        os_name = "windows"
    else:
        os_name = sys_name
    mission_log("STATE", f"検出OS: {os_name} (platform={platform.system()}, arch={platform.machine()})")
    return os_name


def evaluate_rules(rules: list[dict] | None, current_os: str) -> bool:
    """Mojangライブラリのrules配列を評価して許可/拒否を返す"""
    if not rules:
        return True

    allowed = False
    for rule in rules:
        action = rule.get("action", "allow")
        os_rule = rule.get("os")
        matches = True

        if isinstance(os_rule, dict):
            target_name = os_rule.get("name")
            if target_name and target_name != current_os:
                matches = False
            arch_pattern = os_rule.get("arch")
            if matches and arch_pattern:
                machine = platform.machine().lower()
                if not re.search(arch_pattern, machine):
                    matches = False

        if matches:
            new_allowed = action == "allow"
            if new_allowed != allowed:
                mission_log(
                    "RULE_CHANGE",
                    f"ルール評価変化: allowed {allowed} -> {new_allowed} (action={action}, os={os_rule})",
                )
            allowed = new_allowed

    return allowed


def extract_native_archive(archive_path: Path, natives_dir: Path, exclude_prefixes: list[str] | None = None) -> int:
    """ネイティブアーカイブ(.jar / .zip)から共有ライブラリ(.so / .dll / .dylib)を展開する"""
    natives_dir.mkdir(parents=True, exist_ok=True)
    excludes = exclude_prefixes or ["META-INF/"]
    extracted_count = 0

    with zipfile.ZipFile(archive_path, "r") as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            name = member.filename
            if any(name.startswith(ex) for ex in excludes):
                continue
            if not (name.endswith(".so") or name.endswith(".dll") or name.endswith(".dylib")):
                continue

            out_name = Path(name).name
            out_path = natives_dir / out_name
            with zf.open(member) as src, out_path.open("wb") as dst:
                dst.write(src.read())
            extracted_count += 1
            mission_log("NATIVE_EXTRACT", f"展開完了: {out_name} -> {out_path}")

    return extracted_count


def collect_and_download_libraries(
    version_json: dict,
    game_dir: Path,
    version_id: str,
    current_os: str,
    force_update: bool = False,
) -> tuple[list[Path], Path]:
    """対象OSに適合するライブラリJARをダウンロードし、ネイティブ展開とクラスパス一覧を返す"""
    libs_dir = game_dir / "libraries"
    natives_dir = game_dir / "natives" / version_id
    natives_dir.mkdir(parents=True, exist_ok=True)

    classpath: list[Path] = []
    libraries = version_json.get("libraries", [])
    mission_log("INFO", f"ライブラリ総数: {len(libraries)} 件 (force_update={force_update})")

    total_natives_extracted = 0

    for lib in libraries:
        lib_name = lib.get("name", "unknown")
        rules = lib.get("rules")
        if not evaluate_rules(rules, current_os):
            continue

        downloads = lib.get("downloads", {})
        artifact = downloads.get("artifact")
        if artifact and artifact.get("url"):
            rel_path = artifact.get("path")
            if not rel_path:
                parts = lib_name.split(":")
                group_path = parts[0].replace(".", "/")
                art_id = parts[1]
                ver = parts[2]
                rel_path = f"{group_path}/{art_id}/{ver}/{art_id}-{ver}.jar"

            jar_path = libs_dir / rel_path
            download_file(
                artifact["url"],
                jar_path,
                artifact.get("sha1"),
                force_update=force_update,
            )
            classpath.append(jar_path)

            # 近年のMojang JSONでは natives ライブラリ自体が artifact として入ることがある
            if "natives" in lib_name.lower() or "lwjgl" in lib_name.lower():
                if jar_path.exists():
                    extracted = extract_native_archive(jar_path, natives_dir)
                    total_natives_extracted += extracted

        # 旧形式 classifiers ベースの natives 定義にも対応
        natives_map = lib.get("natives")
        classifiers = downloads.get("classifiers", {})
        if isinstance(natives_map, dict) and current_os in natives_map:
            classifier_key = natives_map[current_os]
            arch_suffix = "64" if "64" in platform.machine() else "32"
            classifier_key = classifier_key.replace("${arch}", arch_suffix)
            clf_info = classifiers.get(classifier_key)
            if clf_info and clf_info.get("url"):
                clf_path = clf_info.get("path")
                if not clf_path:
                    parts = lib_name.split(":")
                    group_path = parts[0].replace(".", "/")
                    art_id = parts[1]
                    ver = parts[2]
                    clf_path = f"{group_path}/{art_id}/{ver}/{art_id}-{ver}-{classifier_key}.jar"
                native_jar = libs_dir / clf_path
                download_file(
                    clf_info["url"],
                    native_jar,
                    clf_info.get("sha1"),
                    force_update=force_update,
                )
                extract_excludes = lib.get("extract", {}).get("exclude", ["META-INF/"])
                extracted = extract_native_archive(native_jar, natives_dir, exclude_prefixes=extract_excludes)
                total_natives_extracted += extracted

    has_liblwjgl_so = (natives_dir / "liblwjgl.so").exists()
    mission_log(
        "NATIVES_STATUS",
        f"ネイティブ展開数={total_natives_extracted} / natives_dir={natives_dir} / liblwjgl.so存在={has_liblwjgl_so}",
    )
    if current_os == "linux" and not has_liblwjgl_so:
        mission_log(
            "NATIVES_WARN",
            "liblwjgl.so が natives_dir に見つからないぞ！ARM/Android環境やカスタムLWJGLビルドの .so を natives_dir に配置するか、LD_LIBRARY_PATH / -Dorg.lwjgl.librarypath を確認してくれ！",
        )

    mission_log("STATE", f"確定クラスパスライブラリ数: {len(classpath)} 件")
    return classpath, natives_dir


def download_assets(
    version_json: dict,
    game_dir: Path,
    max_assets: int | None = None,
    force_update: bool = False,
) -> str:
    """assetIndexをダウンロードし、各アセットオブジェクトをダウンロードしてassetIndexIdを返す"""
    asset_index_info = version_json.get("assetIndex")
    if not asset_index_info:
        raise RuntimeError("version_json に assetIndex が見つかりません")

    asset_index_id = asset_index_info["id"]
    assets_dir = game_dir / "assets"
    indexes_dir = assets_dir / "indexes"
    objects_dir = assets_dir / "objects"

    index_path = indexes_dir / f"{asset_index_id}.json"
    download_file(
        asset_index_info["url"],
        index_path,
        asset_index_info.get("sha1"),
        force_update=force_update,
    )

    with index_path.open("r", encoding="utf-8") as f:
        index_data = json.load(f)

    objects = index_data.get("objects", {})
    total_count = len(objects)
    mission_log(
        "INFO",
        f"アセットインデックス '{asset_index_id}' 読み込み完了: 合計 {total_count} オブジェクト (force_update={force_update})",
    )

    resources_base = "https://resources.download.minecraft.net"
    downloaded = 0

    for asset_name, obj_info in objects.items():
        if max_assets is not None and downloaded >= max_assets:
            mission_log(
                "LIMIT",
                f"max_assets={max_assets} に到達したためアセットDLを一時停止 (残り {total_count - downloaded} 件)",
            )
            break

        obj_hash = obj_info["hash"]
        prefix = obj_hash[:2]
        obj_url = f"{resources_base}/{prefix}/{obj_hash}"
        obj_path = objects_dir / prefix / obj_hash
        download_file(
            obj_url,
            obj_path,
            obj_hash,
            force_update=force_update,
        )
        downloaded += 1
        if downloaded % 250 == 0 or downloaded == total_count:
            mission_log("PROGRESS", f"アセット処理進捗: {downloaded}/{total_count} ({asset_name})")

    return asset_index_id


def _sanitize_game_args(raw_game_args: list[str]) -> list[str]:
    """Quick Play オプションの重複防止と未置換プレースホルダ(${...})の除去を行う"""
    quick_play_flags = {
        "--quickPlayPath",
        "--quickPlaySingleplayer",
        "--quickPlayMultiplayer",
        "--quickPlayRealms",
    }
    placeholder_re = re.compile(r"\$\{[^}]+\}")

    cleaned: list[str] = []
    seen_quick_play = False
    i = 0
    while i < len(raw_game_args):
        tok = raw_game_args[i]
        has_next_val = (i + 1) < len(raw_game_args) and not raw_game_args[i + 1].startswith("--")
        next_val = raw_game_args[i + 1] if has_next_val else None

        if tok in quick_play_flags:
            if seen_quick_play or not has_next_val or placeholder_re.search(next_val or ""):
                mission_log(
                    "ARG_SKIP_QP",
                    f"Quick Play 引数を除外: {tok} {next_val if has_next_val else ''} (重複={seen_quick_play}, 未置換={bool(next_val and placeholder_re.search(next_val))})",
                )
                i += 2 if has_next_val else 1
                continue
            seen_quick_play = True
            cleaned.extend([tok, next_val])
            mission_log("ARG_KEEP_QP", f"Quick Play 引数を採用: {tok} {next_val}")
            i += 2
            continue

        if tok.startswith("--") and has_next_val and placeholder_re.search(next_val or ""):
            mission_log("ARG_SKIP_UNSET", f"未置換オプションを除外: {tok} {next_val}")
            i += 2
            continue

        if placeholder_re.search(tok):
            mission_log("ARG_SKIP_TOKEN", f"未置換トークンを除外: {tok}")
            i += 1
            continue

        cleaned.append(tok)
        i += 1

    return cleaned


def build_jvm_and_game_args(
    version_json: dict,
    version_id: str,
    game_dir: Path,
    classpath: list[Path],
    natives_dir: Path,
    asset_index_id: str,
    java_exec: str = "java",
    username: str = "ExplorerPlayer",
    uuid: str = "00000000-0000-0000-0000-000000000000",
    access_token: str = "0",
) -> list[str]:
    """Java起動引数（JVM引数 + メインクラス + ゲーム引数）を構築する"""
    sep = ";" if os.name == "nt" else ":"
    cp_str = sep.join(str(p) for p in classpath)
    main_class = version_json["mainClass"]
    assets_dir = game_dir / "assets"
    natives_dir.mkdir(parents=True, exist_ok=True)

    replacements = {
        "${natives_directory}": str(natives_dir),
        "${launcher_name}": "GeminiProgrammingCorpsCLI",
        "${launcher_version}": "1.6.0",
        "${version_name}": version_id,
        "${game_directory}": str(game_dir),
        "${assets_root}": str(assets_dir),
        "${assets_index_name}": asset_index_id,
        "${auth_player_name}": username,
        "${auth_uuid}": uuid,
        "${auth_access_token}": access_token,
        "${user_type}": "msa",
        "${version_type}": version_json.get("type", "release"),
        "${resolution_width}": "1280",
        "${resolution_height}": "720",
        "${classpath}": cp_str,
    }

    def apply_vars(text: str) -> str:
        out = text
        for k, v in replacements.items():
            if k in out:
                out = out.replace(k, v)
        return out

    jvm_args: list[str] = []
    raw_game_args: list[str] = []
    current_os = detect_os_name()

    args_obj = version_json.get("arguments")
    if isinstance(args_obj, dict):
        mission_log("ARGS_MODE", "モダン形式 (arguments.jvm / arguments.game) で引数構築")
        for item in args_obj.get("jvm", []):
            if isinstance(item, str):
                jvm_args.append(apply_vars(item))
            elif isinstance(item, dict) and evaluate_rules(item.get("rules"), current_os):
                val = item.get("value")
                if isinstance(val, list):
                    jvm_args.extend(apply_vars(x) for x in val)
                elif isinstance(val, str):
                    jvm_args.append(apply_vars(val))

        for item in args_obj.get("game", []):
            if isinstance(item, str):
                raw_game_args.append(apply_vars(item))
            elif isinstance(item, dict) and evaluate_rules(item.get("rules"), current_os):
                val = item.get("value")
                if isinstance(val, list):
                    raw_game_args.extend(apply_vars(x) for x in val)
                elif isinstance(val, str):
                    raw_game_args.append(apply_vars(val))
    else:
        mission_log("ARGS_MODE", "レガシー形式 (minecraftArguments) で引数構築")
        legacy_str = version_json.get("minecraftArguments", "")
        raw_game_args = [apply_vars(tok) for tok in legacy_str.split() if tok]

    game_args = _sanitize_game_args(raw_game_args)

    # LWJGL ライブラリパス指定の保険を追加
    lwjgl_libpath_arg = f"-Dorg.lwjgl.librarypath={natives_dir}"
    if lwjgl_libpath_arg not in jvm_args:
        jvm_args.append(lwjgl_libpath_arg)
        mission_log("JVM_ARG", f"追加: {lwjgl_libpath_arg}")

    if cp_str not in jvm_args:
        jvm_args.extend(["-cp", cp_str])

    cmd = [java_exec, *jvm_args, main_class, *game_args]
    mission_log("CMD_READY", f"実行バイナリ: {java_exec} / メインクラス: {main_class} / 引数トークン総数: {len(cmd)}")
    return cmd


def parse_cli_args(argv: list[str]) -> dict:
    """CLI引数を解析して設定辞書を返す"""
    channel_type = "release"
    explicit_version: str | None = None
    jdk_version: str | None = None
    update_mode = "normal"  # normal | uplib | upgrede | upmin
    dry_run = False
    max_assets: int | None = None

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "-snap":
            prev = channel_type
            channel_type = "snapshot"
            mission_log("ARG_CHANNEL", f"チャンネル変更: {prev} -> {channel_type} (-snap)")
        elif arg == "-rele":
            prev = channel_type
            channel_type = "release"
            mission_log("ARG_CHANNEL", f"チャンネル変更: {prev} -> {channel_type} (-rele)")
        elif arg == "uplib":
            prev = update_mode
            update_mode = "uplib"
            mission_log("ARG_UPDATE", f"アップデートモード変更: {prev} -> {update_mode} (ライブラリのみ更新)")
        elif arg == "upgrede":
            prev = update_mode
            update_mode = "upgrede"
            mission_log("ARG_UPDATE", f"アップデートモード変更: {prev} -> {update_mode} (全部更新)")
        elif arg == "upmin":
            prev = update_mode
            update_mode = "upmin"
            mission_log("ARG_UPDATE", f"アップデートモード変更: {prev} -> {update_mode} (本体JARのみ更新)")
        elif arg == "-v":
            if i + 1 >= len(argv):
                raise ValueError("-v オプションの後にバージョン文字列を指定してください")
            i += 1
            explicit_version = argv[i]
            mission_log("ARG_VERSION", f"指定バージョン設定 -> {explicit_version}")
        elif arg.startswith("-v="):
            explicit_version = arg.split("=", 1)[1]
            mission_log("ARG_VERSION", f"指定バージョン設定 -> {explicit_version}")
        elif arg == "-jdk":
            if i + 1 >= len(argv):
                raise ValueError("-jdk オプションの後にJDKバージョンを指定してください（例: -jdk 26）")
            i += 1
            prev_jdk = jdk_version
            jdk_version = argv[i]
            mission_log("ARG_JDK", f"指定JDKバージョン変更: {prev_jdk} -> {jdk_version}")
        elif arg.startswith("-jdk="):
            prev_jdk = jdk_version
            jdk_version = arg.split("=", 1)[1]
            mission_log("ARG_JDK", f"指定JDKバージョン変更: {prev_jdk} -> {jdk_version}")
        elif arg == "--dry-run":
            dry_run = True
            mission_log("ARG_OPT", "dry_run -> True")
        elif arg.startswith("--max-assets="):
            max_assets = int(arg.split("=", 1)[1])
            mission_log("ARG_OPT", f"max_assets -> {max_assets}")
        else:
            mission_log("WARN_ARG", f"未認識の引数を無視: {arg}")
        i += 1

    return {
        "channel_type": channel_type,
        "explicit_version": explicit_version,
        "jdk_version": jdk_version,
        "update_mode": update_mode,
        "dry_run": dry_run,
        "max_assets": max_assets,
    }


def resolve_target_version_entry(manifest: dict, opts: dict) -> tuple[str, dict]:
    """マニフェストから対象バージョンIDとエントリ辞書を解決する"""
    versions = manifest.get("versions", [])
    explicit_ver = opts["explicit_version"]
    channel = opts["channel_type"]

    if explicit_ver:
        mission_log("RESOLVE", f"-v 指定バージョン '{explicit_ver}' を検索中...")
        for ver in versions:
            if ver.get("id") == explicit_ver:
                mission_log(
                    "TARGET_FOUND",
                    f"指定バージョン確定: id={ver.get('id')}, type={ver.get('type')}, url={ver.get('url')}",
                )
                return ver["id"], ver
        raise RuntimeError(f"指定されたバージョン '{explicit_ver}' が version_manifest.json に見つかりません")

    latest_info = manifest.get("latest", {})
    latest_id = latest_info.get(channel)
    mission_log("RESOLVE", f"チャンネル '{channel}' の最新バージョンID -> {latest_id}")

    if latest_id:
        for ver in versions:
            if ver.get("id") == latest_id:
                mission_log(
                    "TARGET_FOUND",
                    f"最新バージョン確定: id={ver.get('id')}, type={ver.get('type')}, url={ver.get('url')}",
                )
                return ver["id"], ver

    for ver in versions:
        if ver.get("type") == channel:
            mission_log(
                "TARGET_FOUND",
                f"フォールバックで {channel} 先頭エントリ確定: id={ver.get('id')}, url={ver.get('url')}",
            )
            return ver["id"], ver

    raise RuntimeError(f"チャンネル '{channel}' に該当するバージョンが見つかりませんでした")


def main() -> None:
    mission_log("START", "Gemini programming隊 Minecraft JE CLI 起動シーケンス開始！")
    script_dir = detect_script_base_dir()
    opts = parse_cli_args(sys.argv[1:])
    java_exec = resolve_java_executable(opts["jdk_version"])

    game_dir = script_dir / ".mc_je_cli"
    game_dir.mkdir(parents=True, exist_ok=True)
    mission_log("DIR", f"スクリプト基準の作業ディレクトリ確定: {game_dir}")

    # 1. version_manifest.json 取得 & 対象バージョン解決
    manifest = fetch_json(MANIFEST_URL)
    target_version_id, _target_entry = resolve_target_version_entry(manifest, opts)

    # 2. バージョン詳細JSON取得＆保存
    ver_dir = game_dir / "versions" / target_version_id
    ver_json_path = ver_dir / f"{target_version_id}.json"
    force_json_dl = opts["update_mode"] == "upgrede" or not ver_json_path.exists()

    if force_json_dl:
        version_json = fetch_json(_target_entry["url"])
        ver_dir.mkdir(parents=True, exist_ok=True)
        with ver_json_path.open("w", encoding="utf-8") as f:
            json.dump(version_json, f, ensure_ascii=False, indent=2)
        mission_log("SAVED", f"バージョンJSON保存: {ver_json_path}")
    else:
        with ver_json_path.open("r", encoding="utf-8") as f:
            version_json = json.load(f)

    update_mode = opts["update_mode"]
    force_client = update_mode in ("upgrede", "upmin")
    force_libs = update_mode in ("upgrede", "uplib")
    force_assets = update_mode == "upgrede"

    mission_log(
        "UPDATE_FLAGS",
        f"モード={update_mode} -> force_client={force_client}, force_libs={force_libs}, force_assets={force_assets}",
    )

    # 3. クライアント本体JAR取得/更新
    client_dl = version_json.get("downloads", {}).get("client")
    if not client_dl or not client_dl.get("url"):
        raise RuntimeError("downloads.client が見つかりません")
    client_jar_path = ver_dir / f"{target_version_id}.jar"
    download_file(
        client_dl["url"],
        client_jar_path,
        client_dl.get("sha1"),
        force_update=force_client,
    )

    # 4. ライブラリ取得/更新 & ネイティブ展開 & クラスパス構築
    current_os = detect_os_name()
    classpath, natives_dir = collect_and_download_libraries(
        version_json,
        game_dir,
        target_version_id,
        current_os,
        force_update=force_libs,
    )
    classpath.append(client_jar_path)
    mission_log("CLASSPATH", f"クライアントJAR追加完了。合計JAR数: {len(classpath)}")

    # 5. アセット取得/更新
    asset_index_id = download_assets(
        version_json,
        game_dir,
        max_assets=opts["max_assets"],
        force_update=force_assets,
    )

    # 6. 起動コマンド組み立て & 実行
    cmd = build_jvm_and_game_args(
        version_json=version_json,
        version_id=target_version_id,
        game_dir=game_dir,
        classpath=classpath,
        natives_dir=natives_dir,
        asset_index_id=asset_index_id,
        java_exec=java_exec,
    )

    if opts["dry_run"]:
        mission_log("DRY_RUN", "起動コマンド確認モードのため java 実行はスキップします")
        print(" ".join(subprocess.list2cmdline([c]) if os.name == "nt" else repr(c) for c in cmd))
        return

    mission_log("LAUNCH", f"Minecraft {target_version_id} ({java_exec}) 起動プロセスへ突入！")
    proc = subprocess.run(cmd)
    mission_log("EXIT", f"Minecraft プロセス終了コード: {proc.returncode}")


if __name__ == "__main__":
    main()
