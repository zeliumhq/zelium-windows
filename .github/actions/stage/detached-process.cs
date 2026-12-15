// Copyright 2026 The zelium Authors
// You can use, redistribute, and/or modify this source code under
// the terms of the GPL-3.0 license that can be found in the LICENSE file.
//
// Starts a process that outlives the GitHub Actions step that started it, on Windows. remote-cache.ps1
// compiles it (Add-Type) to start reapi-trust-proxy, which serves siso in a later step.
//
// When a step's shell exits while its stdout or stderr pipe is still open, the runner waits 5
// seconds and then kills every live process whose parent is the shell, and theirs, and so on
// (actions/runner src/Runner.Sdk/ProcessInvoker.cs: ProcessExitedHandler, WindowsKillProcessTree,
// which goes by InheritedFromUniqueProcessId). Start-Process -RedirectStandardOutput calls
// CreateProcess with bInheritHandles=TRUE, so a proxy started with it held the shell's copies of
// both pipes: the runner waited the 5 seconds and killed it. The kill can come without a leaked
// pipe too, when the end of the shell's output races its exit.
//
// So the process Start starts
//   - inherits three handles and nothing else: NUL as stdin, and the two files for its output;
//   - has for its parent a placeholder process that never runs and is gone before Start returns,
//     so that it is no live process's child and no walk down the shell's process tree finds it;
//   - is attached to no console, in a process group of its own (DETACHED_PROCESS,
//     CREATE_NEW_PROCESS_GROUP), so no Ctrl+C or Ctrl+Break sent to the build reaches it;
//   - gets exactly the environment it is given. The runner's orphan cleanup at the end of the job
//     still ends it if that has the job's RUNNER_TRACKING_ID.

using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

public static class ZeliumDetachedProcess
{
    private const uint CREATE_SUSPENDED = 0x00000004;
    private const uint DETACHED_PROCESS = 0x00000008;
    private const uint CREATE_NEW_PROCESS_GROUP = 0x00000200;
    private const uint CREATE_UNICODE_ENVIRONMENT = 0x00000400;
    private const uint EXTENDED_STARTUPINFO_PRESENT = 0x00080000;
    private const int STARTF_USESTDHANDLES = 0x00000100;
    private const uint DUPLICATE_SAME_ACCESS = 0x00000002;
    private const uint GENERIC_READ = 0x80000000;
    private const uint GENERIC_WRITE = 0x40000000;
    private const uint FILE_SHARE_ALL = 0x00000007;  // read, write and delete
    private const uint CREATE_ALWAYS = 2;
    private const uint OPEN_EXISTING = 3;
    private const uint FILE_ATTRIBUTE_NORMAL = 0x00000080;
    private const uint WAIT_OBJECT_0 = 0;
    private static readonly IntPtr PROC_THREAD_ATTRIBUTE_PARENT_PROCESS = new IntPtr(0x00020000);

    [StructLayout(LayoutKind.Sequential)]
    private struct STARTUPINFO
    {
        public int cb;
        public IntPtr lpReserved;
        public IntPtr lpDesktop;
        public IntPtr lpTitle;
        public int dwX;
        public int dwY;
        public int dwXSize;
        public int dwYSize;
        public int dwXCountChars;
        public int dwYCountChars;
        public int dwFillAttribute;
        public int dwFlags;
        public short wShowWindow;
        public short cbReserved2;
        public IntPtr lpReserved2;
        public IntPtr hStdInput;
        public IntPtr hStdOutput;
        public IntPtr hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct STARTUPINFOEX
    {
        public STARTUPINFO StartupInfo;
        public IntPtr lpAttributeList;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct PROCESS_INFORMATION
    {
        public IntPtr hProcess;
        public IntPtr hThread;
        public int dwProcessId;
        public int dwThreadId;
    }

    [DllImport("kernel32.dll", EntryPoint = "CreateProcessW", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CreateProcess(string lpApplicationName, StringBuilder lpCommandLine,
        IntPtr lpProcessAttributes, IntPtr lpThreadAttributes, bool bInheritHandles, uint dwCreationFlags,
        IntPtr lpEnvironment, string lpCurrentDirectory, ref STARTUPINFOEX lpStartupInfo,
        out PROCESS_INFORMATION lpProcessInformation);

    [DllImport("kernel32.dll", EntryPoint = "CreateFileW", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateFile(string lpFileName, uint dwDesiredAccess, uint dwShareMode,
        IntPtr lpSecurityAttributes, uint dwCreationDisposition, uint dwFlagsAndAttributes, IntPtr hTemplateFile);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool InitializeProcThreadAttributeList(IntPtr lpAttributeList, int dwAttributeCount,
        int dwFlags, ref IntPtr lpSize);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool UpdateProcThreadAttribute(IntPtr lpAttributeList, uint dwFlags, IntPtr attribute,
        IntPtr lpValue, IntPtr cbSize, IntPtr lpPreviousValue, IntPtr lpReturnSize);

    [DllImport("kernel32.dll")]
    private static extern void DeleteProcThreadAttributeList(IntPtr lpAttributeList);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool DuplicateHandle(IntPtr hSourceProcessHandle, IntPtr hSourceHandle,
        IntPtr hTargetProcessHandle, out IntPtr lpTargetHandle, uint dwDesiredAccess, bool bInheritHandle,
        uint dwOptions);

    [DllImport("kernel32.dll")]
    private static extern IntPtr GetCurrentProcess();

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint ResumeThread(IntPtr hThread);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CloseHandle(IntPtr hObject);

    private static Win32Exception Failed(string what)
    {
        int code = Marshal.GetLastWin32Error();
        return new Win32Exception(code, what + " failed: " + new Win32Exception(code).Message);
    }

    private static string Name(string entry)
    {
        // Windows keeps per-drive directories as variables named =C: and the like.
        int equals = entry.IndexOf('=', 1);
        return equals < 0 ? entry : entry.Substring(0, equals);
    }

    // CreateProcess's environment block: NAME=value strings, sorted by name without regard to case,
    // each ending in a null character, and one more at the end.
    private static IntPtr EnvironmentBlock(string[] environment)
    {
        var entries = new List<string>();
        foreach (string entry in environment)
        {
            if (entry == null || entry.IndexOf('=', 1) < 1 || entry.IndexOf('\0') >= 0)
            {
                // Never the value, which may be a secret.
                throw new ArgumentException("not an environment variable NAME=value: " +
                    (entry == null ? "null" : Name(entry).Replace("\0", "\\0")));
            }
            entries.Add(entry);
        }
        entries.Sort((a, b) => string.Compare(Name(a), Name(b), StringComparison.OrdinalIgnoreCase));
        var block = new StringBuilder();
        foreach (string entry in entries)
        {
            block.Append(entry).Append('\0');
        }
        block.Append('\0');
        // StringToHGlobalUni adds a null character of its own, which is harmless.
        return Marshal.StringToHGlobalUni(block.ToString());
    }

    private static SafeFileHandle Open(string path, uint access, uint disposition)
    {
        // Shared for all, so that the log can be read, and the file removed, while the process
        // writes it.
        SafeFileHandle handle = CreateFile(path, access, FILE_SHARE_ALL, IntPtr.Zero, disposition,
            FILE_ATTRIBUTE_NORMAL, IntPtr.Zero);
        if (handle.IsInvalid)
        {
            throw Failed("CreateFile(" + path + ")");
        }
        return handle;
    }

    private static void Close(ref IntPtr handle)
    {
        if (handle != IntPtr.Zero)
        {
            CloseHandle(handle);
            handle = IntPtr.Zero;
        }
    }

    // Starts `application` (its full path) with `commandLine` (which starts with it, quoted as
    // needed) in `workingDirectory`, with NUL for stdin, stdout and stderr written to the files
    // `stdoutPath` and `stderrPath` (replacing them), and `environment` (NAME=value strings) as its
    // whole environment. Returns it running, its Process holding its handle, so that its exit code
    // stays readable.
    public static Process Start(string application, string commandLine, string workingDirectory,
        string[] environment, string stdoutPath, string stderrPath)
    {
        IntPtr environmentBlock = IntPtr.Zero;
        IntPtr attributeList = IntPtr.Zero;
        IntPtr parentHandle = IntPtr.Zero;
        bool attributeListInitialized = false;
        var placeholder = new PROCESS_INFORMATION();
        var child = new PROCESS_INFORMATION();
        var files = new SafeFileHandle[3];
        Process started = null;
        try
        {
            environmentBlock = EnvironmentBlock(environment);

            // The parent: the same executable, created suspended, so that it never runs, and
            // inheriting nothing. The child gets the handles to inherit from it (see below), and
            // its token and job, which are copies of this process's.
            var placeholderInfo = new STARTUPINFOEX();
            placeholderInfo.StartupInfo.cb = Marshal.SizeOf(typeof(STARTUPINFO));
            if (!CreateProcess(application, new StringBuilder("\"" + application + "\""), IntPtr.Zero,
                    IntPtr.Zero, false, CREATE_SUSPENDED | DETACHED_PROCESS | CREATE_UNICODE_ENVIRONMENT,
                    environmentBlock, workingDirectory, ref placeholderInfo, out placeholder))
            {
                throw Failed("CreateProcess (the placeholder parent)");
            }

            // A child inherits its handles from the parent given to CreateProcess, so these go
            // into the placeholder, as its only inheritable handles; the values the child's
            // STARTUPINFO names are theirs there.
            files[0] = Open("NUL", GENERIC_READ, OPEN_EXISTING);
            files[1] = Open(stdoutPath, GENERIC_WRITE, CREATE_ALWAYS);
            files[2] = Open(stderrPath, GENERIC_WRITE, CREATE_ALWAYS);
            var inherited = new IntPtr[3];
            for (int i = 0; i < files.Length; i++)
            {
                if (!DuplicateHandle(GetCurrentProcess(), files[i].DangerousGetHandle(), placeholder.hProcess,
                        out inherited[i], 0, true, DUPLICATE_SAME_ACCESS))
                {
                    throw Failed("DuplicateHandle");
                }
            }

            IntPtr size = IntPtr.Zero;
            InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref size);
            attributeList = Marshal.AllocHGlobal(size);
            if (!InitializeProcThreadAttributeList(attributeList, 1, 0, ref size))
            {
                throw Failed("InitializeProcThreadAttributeList");
            }
            attributeListInitialized = true;
            parentHandle = Marshal.AllocHGlobal(IntPtr.Size);
            Marshal.WriteIntPtr(parentHandle, placeholder.hProcess);
            if (!UpdateProcThreadAttribute(attributeList, 0, PROC_THREAD_ATTRIBUTE_PARENT_PROCESS, parentHandle,
                    new IntPtr(IntPtr.Size), IntPtr.Zero, IntPtr.Zero))
            {
                throw Failed("UpdateProcThreadAttribute");
            }

            var info = new STARTUPINFOEX();
            info.StartupInfo.cb = Marshal.SizeOf(typeof(STARTUPINFOEX));
            info.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
            info.StartupInfo.hStdInput = inherited[0];
            info.StartupInfo.hStdOutput = inherited[1];
            info.StartupInfo.hStdError = inherited[2];
            info.lpAttributeList = attributeList;
            if (!CreateProcess(application, new StringBuilder(commandLine), IntPtr.Zero, IntPtr.Zero, true,
                    CREATE_SUSPENDED | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_UNICODE_ENVIRONMENT |
                    EXTENDED_STARTUPINFO_PRESENT,
                    environmentBlock, workingDirectory, ref info, out child))
            {
                throw Failed("CreateProcess");
            }

            // Suspended, it cannot exit before its Process takes its handle.
            Process process = Process.GetProcessById(child.dwProcessId);
            GC.KeepAlive(process.Handle);

            // Gone before the child runs, and long before the shell exits: the walk of the shell's
            // process tree must not find the placeholder alive, as its child would go with it.
            if (!TerminateProcess(placeholder.hProcess, 0))
            {
                throw Failed("TerminateProcess (the placeholder parent)");
            }
            if (WaitForSingleObject(placeholder.hProcess, 30000) != WAIT_OBJECT_0)
            {
                throw Failed("WaitForSingleObject (the placeholder parent)");
            }

            if (ResumeThread(child.hThread) == uint.MaxValue)
            {
                throw Failed("ResumeThread");
            }
            started = process;
            return process;
        }
        finally
        {
            if (started == null && child.hProcess != IntPtr.Zero)
            {
                TerminateProcess(child.hProcess, 1);
            }
            if (placeholder.hProcess != IntPtr.Zero)
            {
                // Its copies of the three handles close with it.
                TerminateProcess(placeholder.hProcess, 0);
            }
            Close(ref child.hThread);
            Close(ref child.hProcess);
            Close(ref placeholder.hThread);
            Close(ref placeholder.hProcess);
            if (attributeListInitialized)
            {
                DeleteProcThreadAttributeList(attributeList);
            }
            if (attributeList != IntPtr.Zero)
            {
                Marshal.FreeHGlobal(attributeList);
            }
            if (parentHandle != IntPtr.Zero)
            {
                Marshal.FreeHGlobal(parentHandle);
            }
            if (environmentBlock != IntPtr.Zero)
            {
                Marshal.FreeHGlobal(environmentBlock);
            }
            foreach (SafeFileHandle file in files)
            {
                if (file != null)
                {
                    file.Dispose();
                }
            }
        }
    }
}
