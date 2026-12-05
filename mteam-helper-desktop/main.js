const { app, BrowserWindow, Tray, Menu, dialog, shell } = require('electron');
const path = require('path');
const { spawn } = require('child_process');
const fs = require('fs');
const http = require('http');

// 保持对窗口和托盘的引用，防止被垃圾回收
let mainWindow = null;
let tray = null;
let backendProcess = null;
let isQuitting = false;
let restartTimer = null;
let restarting = false;
let restartAttempts = 0;

const BACKEND_PORT = 8001;
const HEALTH_TIMEOUT_MS = 10000;
const MAX_RESTART_ATTEMPTS = 8;
const RESTART_BASE_DELAY_MS = 2000;

// 单实例：第二个进程把焦点交给已有窗口后退出
const gotSingleInstanceLock = app.requestSingleInstanceLock();
if (!gotSingleInstanceLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) {
        mainWindow.restore();
      }
      mainWindow.show();
      mainWindow.focus();
    }
  });
}

function getResourcePath(relativePath) {
  if (app.isPackaged) {
    return path.join(process.resourcesPath, relativePath);
  }
  return path.join(__dirname, relativePath);
}

function getUserDataPath() {
  return app.getPath('userData');
}

function ensureDataDir() {
  const dataDir = path.join(getUserDataPath(), 'data');
  const torrentsDir = path.join(dataDir, 'torrents');

  if (!fs.existsSync(dataDir)) {
    fs.mkdirSync(dataDir, { recursive: true });
  }
  if (!fs.existsSync(torrentsDir)) {
    fs.mkdirSync(torrentsDir, { recursive: true });
  }

  return dataDir;
}

function waitForHealth(timeoutMs = HEALTH_TIMEOUT_MS) {
  const started = Date.now();
  return new Promise((resolve, reject) => {
    const tryOnce = () => {
      const req = http.get(`http://127.0.0.1:${BACKEND_PORT}/health`, (res) => {
        res.resume();
        if (res.statusCode === 200) {
          resolve();
          return;
        }
        retry();
      });
      req.on('error', retry);
      req.setTimeout(1000, () => {
        req.destroy();
        retry();
      });
    };

    const retry = () => {
      if (Date.now() - started >= timeoutMs) {
        reject(new Error(`后端健康检查超时（${timeoutMs / 1000} 秒内 /health 未成功）`));
        return;
      }
      setTimeout(tryOnce, 300);
    };

    tryOnce();
  });
}

function startBackend() {
  return new Promise((resolve, reject) => {
    const dataDir = ensureDataDir();

    let backendPath;
    if (app.isPackaged) {
      backendPath = path.join(process.resourcesPath, 'backend', 'mteam-backend.exe');
    } else {
      backendPath = 'python';
    }

    console.log('启动后端服务:', backendPath);
    console.log('数据目录:', dataDir);

    const env = {
      ...process.env,
      MTEAM_DATA_DIR: dataDir,
      HOST: '127.0.0.1',
    };

    if (app.isPackaged) {
      backendProcess = spawn(backendPath, [], {
        cwd: path.dirname(backendPath),
        env: env,
        stdio: ['pipe', 'pipe', 'pipe']
      });
    } else {
      const mainPy = path.join(__dirname, '..', 'mteam-helper', 'backend', 'main.py');
      backendProcess = spawn(backendPath, [mainPy], {
        cwd: path.join(__dirname, '..', 'mteam-helper', 'backend'),
        env: env,
        stdio: ['pipe', 'pipe', 'pipe']
      });
    }

    backendProcess.stdout.on('data', (data) => {
      console.log(`[Backend] ${data}`);
    });

    backendProcess.stderr.on('data', (data) => {
      console.error(`[Backend Error] ${data}`);
    });

    backendProcess.on('error', (err) => {
      console.error('后端启动失败:', err);
      reject(err);
    });

    backendProcess.on('close', (code) => {
      console.log(`后端进程退出，代码: ${code}`);
      backendProcess = null;
      if (!isQuitting) {
        scheduleBackendRestart();
      }
    });

    waitForHealth(HEALTH_TIMEOUT_MS)
      .then(() => {
        restartAttempts = 0;
        resolve();
      })
      .catch((err) => {
        reject(err);
      });
  });
}

function scheduleBackendRestart() {
  if (isQuitting || restarting) {
    return;
  }
  if (restartAttempts >= MAX_RESTART_ATTEMPTS) {
    dialog.showErrorBox('后端反复崩溃', `已达重启上限（${MAX_RESTART_ATTEMPTS} 次），请检查日志后手动重启。`);
    return;
  }

  restarting = true;
  const delay = Math.min(RESTART_BASE_DELAY_MS * Math.pow(2, restartAttempts), 60000);
  restartAttempts += 1;
  console.log(`将在 ${delay}ms 后重启后端（第 ${restartAttempts} 次）`);

  if (restartTimer) {
    clearTimeout(restartTimer);
  }
  restartTimer = setTimeout(async () => {
    try {
      await startBackend();
      restarting = false;
    } catch (err) {
      console.error('后端重启失败:', err);
      restarting = false;
      scheduleBackendRestart();
    }
  }, delay);
}

function stopBackend() {
  if (restartTimer) {
    clearTimeout(restartTimer);
    restartTimer = null;
  }
  restarting = false;
  if (backendProcess) {
    console.log('停止后端服务...');
    backendProcess.kill('SIGTERM');
    backendProcess = null;
  }
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1400,
    height: 900,
    minWidth: 1000,
    minHeight: 700,
    icon: path.join(__dirname, 'icon.ico'),
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      preload: path.join(__dirname, 'preload.js')
    },
    show: false,
    title: 'M-Team Helper'
  });

  if (app.isPackaged) {
    mainWindow.loadFile(path.join(__dirname, 'frontend', 'index.html'));
  } else {
    mainWindow.loadURL(`http://127.0.0.1:${BACKEND_PORT}`);
  }

  mainWindow.once('ready-to-show', () => {
    mainWindow.show();
  });

  mainWindow.on('close', (event) => {
    if (!isQuitting) {
      event.preventDefault();
      mainWindow.hide();
    }
  });

  mainWindow.on('closed', () => {
    mainWindow = null;
  });

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    shell.openExternal(url);
    return { action: 'deny' };
  });
}

function createTray() {
  const iconPath = path.join(__dirname, 'icon.ico');

  if (!fs.existsSync(iconPath)) {
    console.log('托盘图标不存在，跳过创建托盘');
    return;
  }

  tray = new Tray(iconPath);

  const contextMenu = Menu.buildFromTemplate([
    {
      label: '显示主窗口',
      click: () => {
        if (mainWindow) {
          mainWindow.show();
          mainWindow.focus();
        }
      }
    },
    {
      label: '打开数据目录',
      click: () => {
        shell.openPath(getUserDataPath());
      }
    },
    { type: 'separator' },
    {
      label: '重启后端服务',
      click: async () => {
        restartAttempts = 0;
        stopBackend();
        try {
          await startBackend();
          dialog.showMessageBox({
            type: 'info',
            title: '提示',
            message: '后端服务已重启'
          });
        } catch (err) {
          dialog.showErrorBox('重启失败', String(err.message || err));
        }
      }
    },
    { type: 'separator' },
    {
      label: '退出',
      click: () => {
        isQuitting = true;
        app.quit();
      }
    }
  ]);

  tray.setToolTip('M-Team Helper');
  tray.setContextMenu(contextMenu);

  tray.on('double-click', () => {
    if (mainWindow) {
      mainWindow.show();
      mainWindow.focus();
    }
  });
}

app.whenReady().then(async () => {
  if (!gotSingleInstanceLock) {
    return;
  }

  console.log('M-Team Helper 启动中...');

  try {
    await startBackend();
    console.log('后端服务已启动（/health 通过）');
  } catch (err) {
    console.error('后端启动失败:', err);
    dialog.showErrorBox('启动失败', String(err.message || '后端服务启动失败，请检查日志'));
    isQuitting = true;
    app.quit();
    return;
  }

  createWindow();
  createTray();

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow();
    }
  });
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    // 不退出，保持托盘运行
  }
});

app.on('before-quit', () => {
  isQuitting = true;
  stopBackend();
});

app.on('quit', () => {
  stopBackend();
});

process.on('uncaughtException', (error) => {
  console.error('未捕获的异常:', error);
});
