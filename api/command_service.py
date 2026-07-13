from typing import Any, Dict, List, Optional

from loguru import logger
from surreal_commands import get_command_status, submit_command

from open_notebook.database.repository import ensure_record_id, repo_query
from open_notebook.database.tenant_context import get_current_user_id


class CommandService:
    """Generic service layer for command operations"""

    @staticmethod
    async def submit_command_job(
        module_name: str,  # Actually app_name for surreal-commands
        command_name: str,
        command_args: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Submit a generic command job for background processing"""
        try:
            # Ensure command modules are imported before submitting
            # This is needed because submit_command validates against local registry
            try:
                import commands.podcast_commands  # noqa: F401
            except ImportError as import_err:
                logger.error(f"Failed to import command modules: {import_err}")
                raise ValueError("Command modules not available")

            # surreal-commands expects: submit_command(app_name, command_name, args)
            tenant_user_id = get_current_user_id()
            if tenant_user_id and "user_id" not in command_args:
                command_args = {**command_args, "user_id": tenant_user_id}
            cmd_id = submit_command(
                module_name,  # This is actually the app name (e.g., "open_notebook")
                command_name,  # Command name (e.g., "process_text")
                command_args,  # Input data
            )
            # Convert RecordID to string if needed
            if not cmd_id:
                raise ValueError("Failed to get cmd_id from submit_command")
            cmd_id_str = str(cmd_id)
            logger.info(
                f"Submitted command job: {cmd_id_str} for {module_name}.{command_name}"
            )
            return cmd_id_str

        except Exception as e:
            logger.error(f"Failed to submit command job: {e}")
            raise

    @staticmethod
    async def get_command_status(job_id: str) -> Dict[str, Any]:
        """Get status of any command job"""
        try:
            status = await get_command_status(job_id)
            return {
                "job_id": job_id,
                "status": status.status if status else "unknown",
                "result": status.result if status else None,
                "error_message": getattr(status, "error_message", None)
                if status
                else None,
                "created": str(status.created)
                if status and hasattr(status, "created") and status.created
                else None,
                "updated": str(status.updated)
                if status and hasattr(status, "updated") and status.updated
                else None,
                "progress": getattr(status, "progress", None) if status else None,
            }
        except Exception as e:
            logger.error(f"Failed to get command status: {e}")
            raise

    @staticmethod
    async def list_command_jobs(
        module_filter: Optional[str] = None,
        command_filter: Optional[str] = None,
        status_filter: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """List command jobs with optional filtering"""
        conditions: list[str] = []
        params: Dict[str, Any] = {"limit": max(1, min(limit, 200))}
        if module_filter:
            conditions.append("app = $module_filter")
            params["module_filter"] = module_filter
        if command_filter:
            conditions.append("name = $command_filter")
            params["command_filter"] = command_filter
        if status_filter:
            conditions.append("status = $status_filter")
            params["status_filter"] = status_filter
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return await repo_query(
            f"SELECT * FROM command {where} LIMIT $limit",  # noqa: S608
            params,
        )

    @staticmethod
    async def cancel_command_job(job_id: str) -> bool:
        """Cancel queued work or request cooperative cancellation for active work."""
        try:
            command_id = ensure_record_id(job_id)
            rows = await repo_query("SELECT * FROM $id", {"id": command_id})
            if not rows:
                return False
            status = rows[0].get("status")
            if status == "new":
                await repo_query(
                    "UPDATE $id SET status = 'cancelled', "
                    "error_message = 'Cancelled by user'",
                    {"id": command_id},
                )
                return True
            if status == "running":
                await repo_query(
                    "UPDATE $id SET context.cancel_requested = true",
                    {"id": command_id},
                )
                return True
            return status in {"cancelled", "canceled"}
        except Exception as e:
            logger.error(f"Failed to cancel command job: {e}")
            raise
