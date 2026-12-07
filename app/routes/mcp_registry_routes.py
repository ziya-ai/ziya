"""
API routes for MCP Registry integration.

Only the endpoints that exist nowhere else live here. The bulk of the registry
API (providers, services listing, install, uninstall, tool search, favorites)
is in app.routes.mcp_routes under the same /api/mcp/registry prefix; that
router is included first in app.server, so a duplicate declared here would be
dead code that silently takes over on any include-order change.

Handlers that await nothing are plain ``def`` so Starlette runs them on its
worker threadpool instead of on the event loop (``check_mcp_registry_binary``
walks PATH with ``shutil.which``).  Guarded by
tests/test_mcp_registry_routes_not_event_loop_blocking.py.
"""

import shutil
from typing import Optional
from fastapi import APIRouter, HTTPException, Query

from app.mcp.registry.installation_helper import InstallationHelper
from app.mcp.registry.registry import get_provider_registry
from app.mcp.registry_manager import get_registry_manager
from app.utils.logging_utils import logger

router = APIRouter(prefix="/api/mcp/registry", tags=["mcp"])


@router.get("/check-binary")
def check_mcp_registry_binary():
    """Check if a registry provider's command-line tool is on PATH.

    Providers declare their own tool names, preferred first, and the first
    one found is reported.  With no such provider loaded none is available.
    """
    try:
        found = InstallationHelper.find_registry_cli()
        if found:
            return {"available": True, "path": found[1], "binary": found[0]}
        return {
            "available": False, "path": None, "binary": None,
        }
    except Exception as e:
        logger.error(f"Error checking the registry CLI: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/services/uninstall/{server_name}")
async def uninstall_service_by_name(server_name: str):
    """Uninstall an MCP service by server name."""
    try:
        registry_manager = get_registry_manager()
        result = await registry_manager.uninstall_service(server_name)
        
        if result['status'] == 'error':
            raise HTTPException(status_code=400, detail=result['error'])
        
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error uninstalling service {server_name}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/services/{service_id}/detail")  
async def get_service_detail(
    service_id: str,
    provider_id: Optional[str] = Query(default=None, description="Specific provider to query")
):
    """Get detailed information about a specific service."""
    try:
        provider_registry = get_provider_registry()
        
        provider = None
        if provider_id:
            provider = provider_registry.get_provider(provider_id)
        else:
            # Search all available providers
            for p in provider_registry.get_available_providers():
                if await p.validate_service(service_id):
                    provider = p
                    break
        
        if not provider:
            raise HTTPException(status_code=404, detail=f"Service {service_id} not found")
        
        service = await provider.get_service_detail(service_id)
        
        return {
            "serviceId": service.service_id,
            "serviceName": service.service_name,
            "serviceDescription": service.service_description,
            "version": service.version,
            "status": service.status.value,
            "supportLevel": service.support_level.value,
            "instructions": service.installation_instructions,
            "provider": {
                "id": provider.identifier,
                "name": provider.name,
                "isInternal": provider.is_internal
            }
        }
        
    except Exception as e:
        logger.error(f"Error getting service detail: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/test-connection")
async def test_registry_connection():
    """Test connection to MCP Registry providers."""
    try:
        provider_registry = get_provider_registry()
        results = {}
        
        for provider in provider_registry.get_available_providers():
            if hasattr(provider, 'test_connection'):
                try:
                    result = await provider.test_connection()
                    results[provider.identifier] = {"success": result}
                except Exception as e:
                    results[provider.identifier] = {"success": False, "error": str(e)}
        
        return {"connection_tests": results}
        
    except Exception as e:
        logger.error(f"Error testing registry connections: {e}")
        raise HTTPException(status_code=500, detail=str(e))
