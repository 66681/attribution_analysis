@echo off
chcp 65001 >nul
title Insight 项目一键启动

set ROOT=%~dp0
cd /d "%ROOT%"

:: ---------- marker 文件路径 ----------
set DATA_MARKER=%ROOT%dbmock\.data_generated
set INDEX_MARKER=%ROOT%data-agent\.index_built

echo ============================================
echo   Insight 项目启动脚本
echo ============================================

:: ============================================================
:: 第一步：启动 Docker 容器
:: ============================================================
echo.
echo [1/6] 启动 Docker 容器...

start "data-agent-docker" cmd /c "cd /d "%ROOT%data-agent" && docker compose -f docker/compose.yml up -d && echo data-agent docker 启动完成 && pause"
start "insight-agent-docker" cmd /c "cd /d "%ROOT%insight-agent\docker" && docker compose up -d && echo insight-agent docker 启动完成 && pause"

echo 等待 Docker 容器就绪（15 秒）...
timeout /t 15 /nobreak

:: ============================================================
:: 第二步：初始化数据库（内置 skip_if_exists，已有表会自动跳过）
:: ============================================================
echo.
echo [2/6] 初始化数仓数据库...
cd /d "%ROOT%dbmock"
uv run core/init_db.py
if %errorlevel% neq 0 (
    echo 数据库初始化失败，请检查 Docker 是否已启动
    pause
    exit /b 1
)

:: ============================================================
:: 第三步：生成 Mock 数据（仅首次，约 10w 订单）
:: ============================================================
echo.
echo [3/6] 生成 Mock 数据...
if exist "%DATA_MARKER%" (
    echo 数据已生成，跳过。如需重新生成请删除 %DATA_MARKER%
) else (
    uv run -m core.generators.main
    if %errorlevel% equ 0 (
        type nul > "%DATA_MARKER%"
        echo 数据生成完成。
    ) else (
        echo 数据生成失败！
        pause
        exit /b 1
    )
)

:: ============================================================
:: 第四步：构建 data-agent 元数据索引（仅首次，耗时较长）
:: ============================================================
echo.
echo [4/6] 构建 data-agent 元数据索引...
if exist "%INDEX_MARKER%" (
    echo 索引已构建，跳过。如需重新构建请删除 %INDEX_MARKER%
) else (
    cd /d "%ROOT%data-agent"
    echo 初始化元数据库...
    uv run -m app.scripts.init_db
    if %errorlevel% neq 0 (
        echo 元数据库初始化失败！
        pause
        exit /b 1
    )
    echo 构建元知识索引（耗时较长，请耐心等待）...
    uv run -m app.scripts.build_meta_knowledge -c conf/meta_config.yaml
    if %errorlevel% equ 0 (
        type nul > "%INDEX_MARKER%"
        echo 索引构建完成。
    ) else (
        echo 索引构建失败！
        pause
        exit /b 1
    )
)

cd /d "%ROOT%"

:: ============================================================
:: 第五步：启动各服务
:: ============================================================
echo.
echo [5/6] 启动认证服务 (auth:7100)...
start "auth" cmd /c "cd /d "%ROOT%auth" && title auth:7100 && uv run -m app.main"

echo 等待 auth 就绪（5 秒）...
timeout /t 5 /nobreak

echo.
echo [6/6] 启动归因服务 (insight-agent:7300)...
start "insight-agent" cmd /c "cd /d "%ROOT%insight-agent" && title insight-agent:7300 && uv run app/init_db.py && uv run -m app.main"

echo 等待 insight-agent 就绪（5 秒）...
timeout /t 5 /nobreak

echo 启动 NL2SQL 服务 (data-agent:8000)...
start "data-agent" cmd /c "cd /d "%ROOT%data-agent" && title data-agent:8000 && uv run main.py"

:: ============================================================
echo.
echo ============================================
echo   全部服务启动中：
echo   - auth:           http://localhost:7100
echo   - insight-agent:  http://localhost:7300
echo   - data-agent:     http://localhost:8000
echo ============================================
echo.
echo 各服务在独立窗口运行，关闭窗口即停止服务。
echo 按任意键退出此脚本（不影响已启动的服务）...
pause >nul
