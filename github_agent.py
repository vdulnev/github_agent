import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
from google.antigravity import Agent, LocalAgentConfig, ToolContext, types
from google.antigravity.triggers import TriggerContext
from google.antigravity.hooks import policy, hooks


# Setup logging
logging.basicConfig(level=logging.INFO)

def get_git_toplevel() -> str:
    """Gets the top-level directory of the Git repository."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True
        )
        return os.path.abspath(result.stdout.strip())
    except subprocess.CalledProcessError:
        return None

def get_github_repo_slug(repo_path: str) -> str:
    """Extracts the owner/repo from the remote origin URL."""
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=repo_path,
            check=True,
            capture_output=True,
            text=True
        )
        url = result.stdout.strip()
        match = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
        if match:
            return match.group(1)
    except Exception:
        pass
    return None

# Auto-detect repository settings
REPO_PATH = get_git_toplevel()
GITHUB_REPO = get_github_repo_slug(REPO_PATH) if REPO_PATH else None

# =============================================================================
# 1. Custom Git and GitHub Tools for the Agent
# =============================================================================

def create_issue_worktree(issue_number: int, repo_path: str = None) -> str:
    """Creates a new git worktree and branch for the specified GitHub issue.
    If the worktree already exists, returns its path.
    
    Args:
        issue_number: The number of the GitHub issue.
        repo_path: The absolute path to the main repository. Defaults to auto-detected path.
    """
    if not repo_path:
        repo_path = REPO_PATH
    if not repo_path:
        return "Failed to create worktree: local Git repository path was not provided or detected."
    worktree_name = f"issue-{issue_number}"
    worktree_path = os.path.abspath(os.path.join(repo_path, "..", "worktrees", worktree_name))
    
    if os.path.exists(worktree_path):
        return f"Worktree already exists at: {worktree_path} on branch: {worktree_name}"
    
    try:
        # Create parent directory for worktrees if needed
        os.makedirs(os.path.dirname(worktree_path), exist_ok=True)
        
        # Add a new worktree checkouting main and creating a new branch
        subprocess.run(
            ["git", "worktree", "add", "-b", worktree_name, worktree_path, "main"],
            cwd=repo_path,
            check=True,
            capture_output=True,
            text=True
        )
        return f"Successfully created worktree at: {worktree_path} and checked out branch: {worktree_name}"
    except subprocess.CalledProcessError as e:
        return f"Failed to create worktree: {e.stderr}"


def submit_pull_request(issue_number: int, worktree_path: str) -> str:
    """Commits changes, pushes the branch, and creates or updates the GitHub pull request.
    
    Args:
        issue_number: The GitHub issue number being fixed.
        worktree_path: The absolute path to the worktree where changes were made.
    """
    branch_name = f"issue-{issue_number}"
    try:
        # 1. Add all modifications
        subprocess.run(["git", "add", "."], cwd=worktree_path, check=True)
        
        # 2. Check if there are any changes to commit (to avoid git commit empty error)
        status_res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=worktree_path,
            check=True,
            capture_output=True,
            text=True
        )
        
        if status_res.stdout.strip():
            # Commit changes
            subprocess.run(
                ["git", "commit", "-m", f"Update fix for issue #{issue_number}"],
                cwd=worktree_path,
                check=True,
                capture_output=True
            )
            
        # 3. Push branch to remote
        subprocess.run(
            ["git", "push", "origin", branch_name],
            cwd=worktree_path,
            check=True,
            capture_output=True
        )
        
        # 4. Check if PR already exists using GitHub CLI
        pr_check = subprocess.run(
            ["gh", "pr", "view", branch_name, "--repo", GITHUB_REPO, "--json", "url"],
            capture_output=True,
            text=True
        )
        
        if pr_check.returncode == 0:
            try:
                pr_info = json.loads(pr_check.stdout)
                return f"Pull Request already exists and was successfully updated: {pr_info.get('url')}"
            except Exception:
                pass
        
        # 5. Submit Pull Request using GitHub CLI
        pr_result = subprocess.run(
            ["gh", "pr", "create", "--title", f"Fix: Issue #{issue_number}", "--body", f"Closes #{issue_number}"],
            cwd=worktree_path,
            check=True,
            capture_output=True,
            text=True
        )
        return f"Pull Request successfully created: {pr_result.stdout.strip()}"
    except subprocess.CalledProcessError as e:
        return f"Failed to submit pull request: {e.stderr}"


def clean_merged_issue(issue_number: int, repo_path: str = None) -> str:
    """Removes the git worktree and deletes the local branch for a merged issue.
    
    Args:
        issue_number: The number of the GitHub issue.
        repo_path: The absolute path to the main repository. Defaults to auto-detected path.
    """
    if not repo_path:
        repo_path = REPO_PATH
    if not repo_path:
        return "Failed to clean worktree: local Git repository path was not provided or detected."
    branch_name = f"issue-{issue_number}"
    worktree_path = os.path.abspath(os.path.join(repo_path, "..", "worktrees", branch_name))
    
    results = []
    # 1. Remove the worktree folder and mapping
    try:
        subprocess.run(["git", "worktree", "remove", worktree_path], cwd=repo_path, check=True, capture_output=True)
        results.append(f"Removed worktree at {worktree_path}")
    except subprocess.CalledProcessError as e:
        results.append(f"Failed to remove worktree: {e.stderr.strip()}")
        
    # 2. Delete local branch
    try:
        subprocess.run(["git", "branch", "-d", branch_name], cwd=repo_path, check=True, capture_output=True)
        results.append(f"Deleted local branch {branch_name}")
    except subprocess.CalledProcessError as e:
        # Try force delete if not fully merged into local HEAD yet
        try:
            subprocess.run(["git", "branch", "-D", branch_name], cwd=repo_path, check=True, capture_output=True)
            results.append(f"Force deleted local branch {branch_name}")
        except subprocess.CalledProcessError as e2:
            results.append(f"Failed to delete branch: {e2.stderr.strip()}")
            
    return "\n".join(results)


def send_macos_notification(title: str, message: str, subtitle: str = "") -> str:
    """Sends a native macOS system notification to alert the user.
    
    Args:
        title: The title of the notification.
        message: The body/message content of the notification.
        subtitle: Optional subtitle.
    """
    try:
        message_clean = message.replace('"', '\\"')
        title_clean = title.replace('"', '\\"')
        applescript = f'display notification "{message_clean}" with title "{title_clean}"'
        if subtitle:
            sub_clean = subtitle.replace('"', '\\"')
            applescript += f' subtitle "{sub_clean}"'
        subprocess.run(["osascript", "-e", applescript], check=True)
        return "Notification sent successfully."
    except Exception as e:
        return f"Failed to send notification: {e}"


# =============================================================================
# 2. Background Monitor Trigger
# =============================================================================

async def github_monitor_trigger(ctx: TriggerContext):
    """Background loop that polls GitHub repository for new issues and merged pull requests."""
    # Wait for the agent session to fully initialize and stabilize
    await asyncio.sleep(5)
    
    repo = GITHUB_REPO
    
    # Store tracked issues and PRs in local variables
    processed_issues = set()
    active_prs = {}  # Branch name -> issue number
    
    # On startup, check local worktrees to see if any correspond to merged or open PRs on GitHub
    try:
        wt_list = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=REPO_PATH,
            check=True,
            capture_output=True,
            text=True
        )
        current_wt = None
        for line in wt_list.stdout.splitlines():
            if line.startswith("worktree "):
                current_wt = line.split(" ", 1)[1].strip()
            elif line.startswith("branch ") and current_wt:
                branch_ref = line.split(" ", 1)[1].strip()
                branch_name = branch_ref.replace("refs/heads/", "")
                if branch_name not in ("main", "master") and branch_name.startswith("issue-"):
                    match = re.search(r"issue-(\d+)", branch_name)
                    if match:
                        num = int(match.group(1))
                        # Check PR state on GitHub
                        pr_status = subprocess.run(
                            ["gh", "pr", "view", branch_name, "--repo", repo, "--json", "state"],
                            capture_output=True,
                            text=True
                        )
                        if pr_status.returncode == 0:
                            state = json.loads(pr_status.stdout).get("state")
                            if state == "MERGED":
                                active_prs[branch_name] = num
                                logging.info(f"Detected worktree branch {branch_name} has a MERGED PR on GitHub. Queued for cleanup.")
                                send_macos_notification("GitHub Agent", f"Worktree branch {branch_name} merged. Queued for cleanup.", "Stale Worktree Cleanup")
                            elif state == "OPEN":
                                active_prs[branch_name] = num
                                processed_issues.add(num)
                                logging.info(f"Detected worktree branch {branch_name} has an OPEN PR on GitHub. Monitoring.")
    except Exception as e:
        logging.warning(f"Failed to scan local worktrees for cleanup on startup: {e}")
    
    while True:
        try:
            # A. Fetch open issues
            issue_list = subprocess.run(
                ["gh", "issue", "list", "--repo", repo, "--state", "open", "--json", "number,title,body"],
                check=True,
                capture_output=True,
                text=True
            )
            issues = json.loads(issue_list.stdout)
            for issue in issues:
                num = issue["number"]
                if num not in processed_issues:
                    processed_issues.add(num)
                    
                    # Notify the agent about the issue
                    msg = (
                        f"NEW_ISSUE_DETECTED:\n"
                        f"Issue Number: {num}\n"
                        f"Title: {issue['title']}\n"
                        f"Description: {issue['body']}"
                    )
                    await ctx.send(msg)
                    active_prs[f"issue-{num}"] = num
                    send_macos_notification("GitHub Agent", f"Issue #{num}: {issue['title']}", "New Issue Detected")
            
            # B. Check status of open pull requests
            for branch, num in list(active_prs.items()):
                pr_status = subprocess.run(
                    ["gh", "pr", "view", branch, "--repo", repo, "--json", "state"],
                    capture_output=True,
                    text=True
                )
                if pr_status.returncode == 0:
                    pr_info = json.loads(pr_status.stdout)
                    if pr_info.get("state") == "MERGED":
                        del active_prs[branch]
                        
                        # Notify the agent to clean up the merged branch/worktree
                        msg = f"PR_MERGED: Pull Request for issue #{num} has been merged. Please clean up."
                        await ctx.send(msg)
                        send_macos_notification("GitHub Agent", f"PR for issue #{num} merged. Cleaning up...", "Merge Clean Up")
                        
        except Exception as e:
            logging.error(f"Error in GitHub Monitor Trigger: {e}")
            
        print("[System] Polling GitHub (no changes detected). Sleeping for 60s...", flush=True)
        await asyncio.sleep(60)  # Check every 60 seconds


@hooks.on_session_start
async def on_session_start():
    print("\n[System] Agent session started.", flush=True)

@hooks.on_session_end
async def on_session_end():
    print("\n[System] Agent session ended.", flush=True)

@hooks.pre_turn
async def pre_turn(data: str) -> types.HookResult:
    print(f"\n[Prompt/Trigger Received] {data}", flush=True)
    return types.HookResult(allow=True)

@hooks.post_turn
async def post_turn(data: str):
    print(f"\n[Agent Response] {data}\n", flush=True)

@hooks.pre_tool_call_decide
async def pre_tool_call_decide(data: types.ToolCall) -> types.HookResult:
    print(f"\n[Tool Call] {data.name} with args: {data.args}", flush=True)
    return types.HookResult(allow=True)

@hooks.post_tool_call
async def post_tool_call(data):
    print(f"[Tool Result] {data}", flush=True)

@hooks.on_tool_error
async def on_tool_error(data: Exception):
    print(f"\n[Tool Error] {data}\n", flush=True)
    return None


# =============================================================================
# 3. Agent Execution Setup
# =============================================================================

async def main():
    global REPO_PATH, GITHUB_REPO
    
    parser = argparse.ArgumentParser(description="Start the GitHub Engineering Agent.")
    parser.add_argument(
        "--repo-path", "-r",
        help="Path to the local Git repository. If not specified, the script will attempt auto-detection."
    )
    parser.add_argument(
        "--retry", "-t",
        type=int,
        help="Force the agent to re-run and update an existing PR for the specified issue number."
    )
    parser.add_argument(
        "--message", "-m",
        help="Additional context, feedback, or instructions to pass to the agent during retry."
    )
    args = parser.parse_args()
    
    if args.repo_path:
        REPO_PATH = os.path.abspath(args.repo_path)
        GITHUB_REPO = get_github_repo_slug(REPO_PATH)
        
    if not REPO_PATH or not GITHUB_REPO:
        logging.error("Failed to resolve git repository or GitHub slug. Please specify --repo-path or run from inside a Git repository with a remote configuration.")
        return
        
    logging.info(f"Using local repository: {REPO_PATH}")
    logging.info(f"Using GitHub repository: {GITHUB_REPO}")
    
    worktrees_dir = os.path.abspath(os.path.join(REPO_PATH, "..", "worktrees"))
    
    agent_config = LocalAgentConfig(
        system_instructions=(
            "You are an autonomous engineering agent that monitors a GitHub repository. "
            "When you receive 'NEW_ISSUE_DETECTED' or 'RETRY_ISSUE_DETECTED', you must:\n"
            "1. Call 'create_issue_worktree' to get or create the worktree and branch for the issue.\n"
            "2. Navigate to that worktree directory, inspect the files, write a fix/improvement, and verify it.\n"
            "3. Call 'submit_pull_request' to commit, push the branch, and create/update the pull request.\n\n"
            "When you receive 'PR_MERGED', you must:\n"
            "1. Call 'clean_merged_issue' to delete the worktree and clean up the local branch.\n\n"
            "You can call 'send_macos_notification' to inform the user of your progress (e.g. when you successfully submit/update a PR or complete a cleanup)."
        ),
        tools=[
            create_issue_worktree,
            submit_pull_request,
            clean_merged_issue,
            send_macos_notification
        ],
        triggers=[github_monitor_trigger],
        hooks=[
            on_session_start,
            on_session_end,
            pre_turn,
            post_turn,
            pre_tool_call_decide,
            post_tool_call,
            on_tool_error
        ],
        workspaces=[REPO_PATH, worktrees_dir],
        policies=[policy.allow_all()],
        config_data={
            "github_repo": GITHUB_REPO
        }
    )

    logging.info("Starting GitHub Engineering Agent...")
    async with Agent(agent_config) as agent:
        # Initialize conversation session to prevent earliest step index out of bounds error
        logging.info("Initializing conversation session...")
        
        if args.retry:
            try:
                issue_info = subprocess.run(
                    ["gh", "issue", "view", str(args.retry), "--repo", GITHUB_REPO, "--json", "title,body"],
                    check=True,
                    capture_output=True,
                    text=True
                )
                issue_data = json.loads(issue_info.stdout)
                prompt = (
                    f"RETRY_ISSUE_DETECTED:\n"
                    f"Issue Number: {args.retry}\n"
                    f"Title: {issue_data['title']}\n"
                    f"Description: {issue_data['body']}\n\n"
                )
                if args.message:
                    prompt += f"User's Additional Feedback/Instructions:\n{args.message}\n\n"
                prompt += f"The worktree and branch already exist. Please inspect the code, make the necessary improvements to fix the issue, and update the PR."
            except Exception as e:
                logging.warning(f"Could not fetch issue details from GitHub: {e}")
                prompt = f"RETRY_ISSUE_DETECTED: Issue Number: {args.retry}.\n"
                if args.message:
                    prompt += f"User's Additional Feedback/Instructions:\n{args.message}\n\n"
                prompt += "The worktree and branch already exist. Please inspect the existing worktree, improve the fix, and update the PR."
            
            response = await agent.chat(prompt)
        else:
            response = await agent.chat("System started. Begin monitoring the repository.")
            
        logging.info(f"Agent response: {await response.text()}")
        
        print(f"\n[System] Monitoring GitHub repository '{GITHUB_REPO}'...")
        print("[System] Standing by for new issues or merged Pull Requests. Press Ctrl+C to stop.\n", flush=True)
        
        try:
            # Keep agent running to poll triggers in the background
            while True:
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

if __name__ == "__main__":
    asyncio.run(main())
