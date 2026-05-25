# Autonomous GitHub Engineering Agent Setup Guide

This guide details how to build and configure a proactive agent using the **Google Antigravity (AGY) SDK** to automatically monitor GitHub issues, implement fixes in isolated worktrees, submit pull requests, and clean up worktrees and branches once merged.

---

## 1. Core Architecture Design

The agent is composed of:
1. **GitHub Monitor Trigger**: A background loop that polls the GitHub API (via the GitHub CLI `gh`) to discover new open issues and monitor the status of pull requests.
2. **Git & GitHub Custom Tools**: Dedicated Python functions registered as tools for the agent to safely perform git worktree actions, branch commits/pushes, and pull request submissions.
3. **Agent Loop**: The core LLM runtime driven by System Instructions instructing the agent to act on new issues, apply code fixes, verify them, and clean up after merge notifications.

```mermaid
graph TD
    Trigger[GitHub Monitor Trigger] -->|Polls GitHub| GH{GitHub API}
    GH -->|New Issue Detected| Trigger
    Trigger -->|Pushes Notification| Agent[Antigravity Agent]
    Agent -->|Invokes Tool| CW[create_issue_worktree]
    Agent -->|Modifies Code| WT[Issue Worktree]
    Agent -->|Invokes Tool| PR[submit_pull_request]
    GH -->|PR Merged| Trigger
    Trigger -->|Pushes Notification| Agent
    Agent -->|Invokes Tool| CL[clean_merged_issue]
```

---

## 2. Prerequisites & Installation

Verify that the following packages are installed and configured:

```bash
# 1. Install Google Antigravity SDK (ensure valid environment)
pip install google-antigravity

# 2. Ensure GitHub CLI is installed and authenticated
brew install gh
gh auth login
```

Ensure your `GEMINI_API_KEY` is exported in your environment:
```bash
export GEMINI_API_KEY="your-gemini-api-key"
```

---

## 3. Implementation Code

Save the following configuration as a Python script (e.g., `github_agent.py`):

```python
import asyncio
import json
import logging
import os
import subprocess
from google.antigravity import Agent, LocalAgentConfig, ToolContext
from google.antigravity.triggers import TriggerContext

# Setup logging
logging.basicConfig(level=logging.INFO)

# =============================================================================
# 1. Custom Git and GitHub Tools for the Agent
# =============================================================================

def create_issue_worktree(issue_number: int, repo_path: str) -> str:
    """Creates a new git worktree and branch for the specified GitHub issue.
    
    Args:
        issue_number: The number of the GitHub issue.
        repo_path: The absolute path to the main repository.
    """
    worktree_name = f"issue-{issue_number}"
    worktree_path = os.path.abspath(os.path.join(repo_path, "..", "worktrees", worktree_name))
    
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
    """Commits changes, pushes the branch, and creates a GitHub pull request.
    
    Args:
        issue_number: The GitHub issue number being fixed.
        worktree_path: The absolute path to the worktree where changes were made.
    """
    branch_name = f"issue-{issue_number}"
    try:
        # 1. Add all modifications
        subprocess.run(["git", "add", "."], cwd=worktree_path, check=True)
        
        # 2. Commit changes
        subprocess.run(
            ["git", "commit", "-m", f"Fix issue #{issue_number}"],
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
        
        # 4. Submit Pull Request using GitHub CLI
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


def clean_merged_issue(issue_number: int, repo_path: str) -> str:
    """Removes the git worktree and deletes the local branch for a merged issue.
    
    Args:
        issue_number: The number of the GitHub issue.
        repo_path: The absolute path to the main repository.
    """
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


# =============================================================================
# 2. Background Monitor Trigger
# =============================================================================

async def github_monitor_trigger(ctx: TriggerContext):
    """Background loop that polls GitHub repository for new issues and merged pull requests."""
    repo = ctx.config_data.get("github_repo")  # Loaded from agent config
    
    # Store tracked issues and PRs in persistent state across turns
    processed_issues = ctx.get_state("processed_issues", set())
    active_prs = ctx.get_state("active_prs", {})  # Branch name -> issue number
    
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
                    ctx.set_state("processed_issues", processed_issues)
                    
                    # Notify the agent about the issue
                    msg = (
                        f"NEW_ISSUE_DETECTED:\n"
                        f"Issue Number: {num}\n"
                        f"Title: {issue['title']}\n"
                        f"Description: {issue['body']}"
                    )
                    await ctx.send(msg)
                    active_prs[f"issue-{num}"] = num
                    ctx.set_state("active_prs", active_prs)
            
            # B. Check status of open pull requests
            for branch, num in list(active_prs.items()):
                pr_status = subprocess.run(
                    ["gh", "pr", "view", branch, "--repo", repo, "--json", "state,merged"],
                    capture_output=True,
                    text=True
                )
                if pr_status.returncode == 0:
                    pr_info = json.loads(pr_status.stdout)
                    if pr_info.get("state") == "MERGED" or pr_info.get("merged") == True:
                        del active_prs[branch]
                        ctx.set_state("active_prs", active_prs)
                        
                        # Notify the agent to clean up the merged branch/worktree
                        msg = f"PR_MERGED: Pull Request for issue #{num} has been merged. Please clean up."
                        await ctx.send(msg)
                        
        except Exception as e:
            logging.error(f"Error in GitHub Monitor Trigger: {e}")
            
        await asyncio.sleep(60)  # Check every 60 seconds


# =============================================================================
# 3. Agent Execution Setup
# =============================================================================

async def main():
    repo_path = "/path/to/your/local/git/repository"
    
    agent_config = LocalAgentConfig(
        system_instructions=(
            "You are an autonomous engineering agent that monitors a GitHub repository. "
            "When you receive 'NEW_ISSUE_DETECTED', you must:\n"
            "1. Call 'create_issue_worktree' to create a clean worktree and branch for the issue.\n"
            "2. Navigate to that worktree directory, inspect the files, write a fix, and verify it.\n"
            "3. Call 'submit_pull_request' to commit, push the branch, and open the pull request.\n\n"
            "When you receive 'PR_MERGED', you must:\n"
            "1. Call 'clean_merged_issue' to delete the worktree and clean up the local branch."
        ),
        tools=[
            create_issue_worktree,
            submit_pull_request,
            clean_merged_issue
        ],
        triggers=[github_monitor_trigger],
        config_data={
            "github_repo": "your-username/your-repo-name"
        }
    )

    logging.info("Starting GitHub Engineering Agent...")
    async with Agent(agent_config) as agent:
        # Keep agent running to poll triggers in the background
        while True:
            await asyncio.sleep(1)

if __name__ == "__main__":
    asyncio.run(main())
```

---

## 4. Key Security & Safety Practices

* **Predicate Policies**: You can enforce predicates (like confirming `git worktree remove` or `gh pr create`) using the Safety Policies feature in the SDK to ensure the agent doesn't execute arbitrary or destructive commands outside the worktree.
* **API Scope Restraints**: Restrict the GitHub Personal Access Token (PAT) used by `gh` to have `repo` scope only. Do not grant root administrative rights.
* **Worktree Sandbox**: Ensure worktrees are generated in a dedicated scratch directory (`../worktrees/`) isolated from your system's critical documents or config folders.
