from fastapi import APIRouter, Depends, HTTPException, Form, Request
from sqlalchemy.orm import Session
from typing import Optional
import logging
import json
import ipaddress
import requests
import subprocess

from .database import get_db, Profile, Submission
from .schemas import ProfileResponse, ProfileStatusResponse
from .db_interface import db_list_profiles, db_create_profile, db_get_profile_by_id
from .agent.agent_api import AgentApi
from .agent.rededr_agent import RedEdrAgentApi as RedEdrApi
from .token_auth import require_auth
from .connectors.connectors import connectors
from .connectors.connector_proxmox import ConnectorProxmox
from .token_auth import get_user_from_request

router = APIRouter()
logger = logging.getLogger(__name__)


def _censor_profile_for_nonadmin(profile: Profile, is_admin: bool) -> dict:
    """Helper to remove sensitive data from profiles for non-admin users"""
    result = {
        "id": profile.id,
        "name": profile.name,
        "connector": profile.connector,
        "vm_ip": profile.vm_ip,
        "port": profile.port,
        "rededr_port": profile.rededr_port,
        "default_drop_path": profile.default_drop_path,
        "comment": profile.comment,
        "created_at": profile.created_at,
        "enabled": profile.enabled,
    }
    
    if is_admin:
        result["data"] = profile.data
        result["password"] = profile.password
    else:
        result["data"] = {}
        result["password"] = ""
    
    return result


def _parse_optional_int(value: Optional[str], field_name: str) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    value = value.strip()
    if value == "":
        return None
    try:
        return int(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field_name} must be an integer")


@router.get("/profiles")
async def get_profiles(request: Request, db: Session = Depends(get_db)):
    """Get available profiles"""
    profiles = db_list_profiles(db)
    is_admin = get_user_from_request(request) == "admin"

    # Convert to dict format similar to old templates
    ret = {}
    for profile in profiles:
        # Guests only get to see enabled profiles
        if not is_admin and not profile.enabled:
            continue
        requires_password: bool = len(profile.password) > 0
        profile_data = _censor_profile_for_nonadmin(profile, is_admin)
        ret[profile.name] = {
            **profile_data,
            "require_password": requires_password,
        }
    return ret


@router.post("/profiles")
async def create_profile(
    name: str = Form(...),
    connector: str = Form(...),
    vm_ip: str = Form(...),
    port: int = Form(...),
    rededr_port: Optional[str] = Form(None),
    default_drop_path: Optional[str] = Form(""),
    comment: Optional[str] = Form(""),
    password: Optional[str] = Form(""),
    data: str = Form(...),
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
    mde: Optional[str] = Form(None),
):
    """Create a new profile"""
    try:
        # Parse JSON data
        try:
            data_dict = json.loads(data)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid JSON in data field")

        # Parse JSON in mde field if provided
        mde_dict: Optional[dict] = None
        if mde:
            try:
                mde_dict = json.loads(mde)
            except json.JSONDecodeError:
                raise HTTPException(status_code=400, detail="Invalid JSON in mde field")
            
        # Check if profile name is alphanumeric with underscores and dashes, no spaces
        import re
        if not re.match(r'^[a-zA-Z0-9_-]+$', name):
            raise HTTPException(status_code=400, detail="Profile name must be alphanumeric with underscores and dashes, no spaces")

        # Validate connector against registered connectors
        valid_connectors = list(connectors.get_all().keys())
        if connector not in valid_connectors:
            raise HTTPException(status_code=400, detail=f"Invalid connector '{connector}'. Must be one of: {valid_connectors}")
        
        # Check if profile name already exists
        existing_profile = db.query(Profile).filter(Profile.name == name).first()
        if existing_profile:
            raise HTTPException(status_code=400, detail=f"Profile with name '{name}' already exists")
        
        rededr_port_value = _parse_optional_int(rededr_port, "RedEdr port")

        # Create the profile
        profile_id = db_create_profile(
            db=db,
            name=name,
            connector=connector,
            vm_ip=vm_ip,
            port=port,
            rededr_port=rededr_port_value,
            data=data_dict,
            default_drop_path=default_drop_path or "",
            comment=comment or "",
            password=password or "",
        )
        
        # Return the created profile
        created_profile = db.query(Profile).filter(Profile.id == profile_id).first()
        if not created_profile:
            raise HTTPException(status_code=500, detail="Failed to retrieve created profile")
            
        return {
            "id": created_profile.id,
            "name": created_profile.name,
            "connector": created_profile.connector,
            "port": created_profile.port,
            "default_drop_path": created_profile.default_drop_path,
            "comment": created_profile.comment,
            "data": created_profile.data,
            "created_at": created_profile.created_at
        }
        
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error creating profile: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to create profile: {str(e)}")


@router.get("/profiles/{profile_id}", response_model=ProfileResponse)
async def get_profile(request: Request, profile_id: int, db: Session = Depends(get_db)):
    """Get a specific profile by ID"""
    db_profile = db_get_profile_by_id(db, profile_id)

    if db_profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")

    is_admin = get_user_from_request(request) == "admin"
    if not is_admin and not db_profile.enabled:
        raise HTTPException(status_code=404, detail="Profile not found")
    return _censor_profile_for_nonadmin(db_profile, is_admin)


@router.get("/profiles/{profile_id}/status", response_model=ProfileStatusResponse)
async def get_profile_status(profile_id: int, db: Session = Depends(get_db)):
    """Get status which checks if the profile's IP and port are reachable"""
    db_profile: Profile = db_get_profile_by_id(db, profile_id)
    if db_profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    
    vm_ip: str = ""
    port: int = db_profile.port
    rededr_port = db_profile.rededr_port
    
    agent_alive: bool = False
    agent_inuse: Optional[bool] = None
    rededr_alive: Optional[bool] = None
    vm_status: str = ""

    # Do not contact the VM of a disabled profile
    if not db_profile.enabled:
        return {
            "id": db_profile.id,
            "vm_ip": db_profile.vm_ip,
            "port": port,
            "rededr_port": rededr_port,

            "agent_alive": False,
            "agent_inuse": None,
            "rededr_alive": None,
            "vm_status": "",
        }

    if db_profile.connector == "Live": 
        vm_ip = db_profile.vm_ip or ""
        vm_status = ""
    elif db_profile.connector == "Proxmox":
        vm_ip = db_profile.vm_ip or ""
        proxmox_id = db_profile.data.get('proxmox_id', '')
        if vm_ip == "" or proxmox_id == "":
            raise HTTPException(status_code=400, detail="Profile does not have ip or proxmox_id configured")
        
        # Get Proxmox connector
        proxmox_connector = connectors.get("Proxmox")
        if not proxmox_connector or not isinstance(proxmox_connector, ConnectorProxmox):
            raise HTTPException(status_code=500, detail="Proxmox connector not available")
        proxmox_manager = proxmox_connector.proxmox_manager
        vm_status = proxmox_manager.StatusVm(proxmox_id)
    elif db_profile.connector == "Azure":
        return {
            "id": db_profile.id,
            "vm_ip": "",
            "port": 0,
            "rededr_port": 0,

            "agent_alive": False,
            "agent_inuse": False,
            "rededr_alive": None,
            "vm_status": "",
        }

    # Check agent port status
    agentApi: AgentApi = AgentApi(vm_ip, port)
    if agentApi.IsReachable():
        agent_alive = True

        # Check if agent is in use
        if agentApi.IsInUse():
            agent_inuse = True
        else:
            agent_inuse = False
    else:
        agent_alive = False

    if rededr_port is not None and rededr_port > 0:
        # Check rededr agent status
        rededrApi = RedEdrApi(vm_ip, rededr_port)
        if rededrApi.IsReachable():
            rededr_alive = True
        else:
            rededr_alive = False

    return {
        "id": db_profile.id,
        "vm_ip": vm_ip,
        "port": port,
        "rededr_port": rededr_port,

        "agent_alive": agent_alive,
        "agent_inuse": agent_inuse,
        "rededr_alive": rededr_alive,
        "vm_status": vm_status,
    }


@router.put("/profiles/{profile_id}")
async def update_profile(
    profile_id: int,
    name: str = Form(...),
    connector: str = Form(...),
    vm_ip: str = Form(...),
    port: int = Form(...),
    rededr_port: Optional[str] = Form(None),
    default_drop_path: str = Form(""),
    comment: str = Form(""),
    data: str = Form(...),
    password: Optional[str] = Form(""),
    mde: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Update a profile"""
    try:
        # Find the profile
        profile = db.query(Profile).filter(Profile.id == profile_id).first()
        if not profile:
            raise HTTPException(status_code=404, detail="Profile not found")
        
        # Parse JSON data
        try:
            data_dict = json.loads(data)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid JSON in data field")
        
        # Validate connector against registered connectors
        valid_connectors = list(connectors.get_all().keys())
        if connector not in valid_connectors:
            raise HTTPException(status_code=400, detail=f"Invalid connector '{connector}'. Must be one of: {valid_connectors}")

        # Check if new name conflicts with existing profile (excluding current one)
        if name != profile.name:
            existing = db.query(Profile).filter(Profile.name == name, Profile.id != profile_id).first()
            if existing:
                raise HTTPException(status_code=400, detail=f"Profile with name '{name}' already exists")
        
        # Validate profile name format (alphanumeric with underscores and dashes, no spaces)
        import re
        if not re.match(r'^[a-zA-Z0-9_-]+$', name):
            raise HTTPException(status_code=400, detail="Profile name must be alphanumeric with underscores and dashes, no spaces")
        
        mde_dict: Optional[dict] = None
        if mde is not None:
            trimmed = mde.strip()
            if trimmed == "":
                mde_dict = {}
            else:
                try:
                    mde_dict = json.loads(trimmed)
                except json.JSONDecodeError:
                    raise HTTPException(status_code=400, detail="Invalid JSON in mde field")
        
        rededr_port_value = _parse_optional_int(rededr_port, "RedEdr port")

        # Update fields
        profile.name = name
        profile.connector = connector
        profile.vm_ip = vm_ip
        profile.port = port
        if rededr_port_value is not None or (rededr_port is not None and rededr_port.strip() == ""):
            profile.rededr_port = rededr_port_value
        profile.default_drop_path = default_drop_path
        profile.comment = comment
        profile.data = data_dict
        profile.password = password or ""
        if mde_dict is not None:
            profile.data["edr_mde"] = mde_dict
        
        db.commit()
        db.refresh(profile)
        
        return {
            "id": profile.id,
            "name": profile.name,
            "connector": profile.connector,
            "vm_ip": profile.vm_ip,
            "port": profile.port,
            "default_drop_path": profile.default_drop_path,
            "comment": profile.comment,
            "data": profile.data,
            "password": password or "",
            "created_at": profile.created_at
        }
        
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error updating profile {profile_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to update profile: {str(e)}")


@router.delete("/profiles/{profile_id}")
async def delete_profile(
    profile_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Delete a profile"""
    db_profile = db_get_profile_by_id(db, profile_id)
    if db_profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    
    # Check if profile is being used by any submissions
    submissions_using_profile = db.query(Submission).filter(Submission.profile_id == profile_id).count()
    if submissions_using_profile > 0:
        raise HTTPException(status_code=400, detail=f"Cannot delete profile: {submissions_using_profile} submissions are using this profile")
    
    db.delete(db_profile)
    db.commit()
    return {"message": f"Profile '{db_profile.name}' deleted successfully"}


@router.post("/profiles/{profile_id}/enabled")
async def set_profile_enabled(
    profile_id: int,
    enabled: bool = Form(...),
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Enable or disable a profile for new submissions"""
    db_profile = db_get_profile_by_id(db, profile_id)
    if db_profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")

    db_profile.enabled = enabled
    db.commit()

    state = "enabled" if enabled else "disabled"
    logger.info(f"Profile {profile_id} ({db_profile.name}) {state}")
    return {"message": f"Profile '{db_profile.name}' {state}", "enabled": enabled}


@router.post("/profiles/{profile_id}/release_lock")
async def release_profile_lock(
    profile_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Force-release an agent lock for authenticated operator recovery."""
    db_profile = db.query(Profile).filter(Profile.id == profile_id).first()
    if db_profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    
    # Get IP and port from profile data
    # As this is usually just used by Live, take it from profile data
    vm_ip = db_profile.vm_ip
    port = db_profile.port
    
    if not vm_ip or not port:
        raise HTTPException(status_code=400, detail="Profile does not have IP or port configured")
    
    try:
        # This client did not acquire the lock: omit its unrelated owner token.
        # Worker cleanup still uses the default owner-checked ReleaseLock().
        agentApi = AgentApi(vm_ip, port)
        if agentApi.ReleaseLock(force=True):
            logger.info(f"Successfully released lock for profile {profile_id} ({db_profile.name}) at {vm_ip}:{port}")
            return {"message": f"Lock released successfully for profile '{db_profile.name}'"}
        else:
            logger.warning(f"Failed to release lock for profile {profile_id} ({db_profile.name}) at {vm_ip}:{port}")
            raise HTTPException(status_code=500, detail="Failed to release lock on agent")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error releasing lock for profile {profile_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error releasing lock: {str(e)}")


@router.post("/profiles/{profile_id}/reboot")
async def reboot(
    profile_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth)
):
    """Reboot the VM associated with the profile"""

    db_profile = db.query(Profile).filter(Profile.id == profile_id).first()
    if db_profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    
    vm_ip = db_profile.vm_ip or ""
    if vm_ip == "":
        raise HTTPException(status_code=400, detail="Profile does not have ip configured")
    try:
        ipaddress.ip_address(vm_ip)
    except ValueError:
        raise HTTPException(status_code=400, detail="Profile has an invalid IP address configured")
    try:
        # Execute SSH reboot command
        subprocess.run(
            ["ssh", f"hacker@{vm_ip}", "shutdown", "/r", "/t", "0"],
            check=True,
            timeout=30
        )
        logger.info(f"Reboot command issued for profile {profile_id} ({db_profile.name})")
        return {"message": "Reboot command issued"}
    except subprocess.TimeoutExpired:
        logger.warning(f"Reboot command timed out for profile {profile_id}")
        return {"message": "Reboot command issued (timeout waiting for response)"}
    except subprocess.CalledProcessError as e:
        logger.error(f"Reboot command failed for profile {profile_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to execute reboot command: {str(e)}")
    except Exception as e:
        logger.error(f"Error rebooting profile {profile_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error issuing reboot: {str(e)}")


@router.post("/profiles/{profile_id}/revert")
async def revert(
    profile_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth)
):
    """Revert the Proxmox VM to snapshot (stop, revert, start)"""

    db_profile = db.query(Profile).filter(Profile.id == profile_id).first()
    if db_profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    
    if db_profile.connector != "Proxmox":
        raise HTTPException(status_code=400, detail="Revert operation is only supported for Proxmox profiles")
    
    # Get VM configuration from profile data
    proxmox_id = db_profile.data.get('proxmox_id')
    proxmox_snapshot = db_profile.data.get('proxmox_snapshot')
    
    if not proxmox_id or not proxmox_snapshot:
        raise HTTPException(status_code=400, detail="Profile does not have proxmox_id or proxmox_snapshot configured")
    
    try:
        # Get Proxmox connector
        proxmox_connector = connectors.get("Proxmox")
        if not proxmox_connector or not isinstance(proxmox_connector, ConnectorProxmox):
            raise HTTPException(status_code=500, detail="Proxmox connector not available")
        
        proxmox_manager = proxmox_connector.proxmox_manager
        
        # Stop VM
        logger.info(f"Stopping VM {proxmox_id} for profile {profile_id} ({db_profile.name})")
        if not proxmox_manager.StopVm(proxmox_id):
            raise HTTPException(status_code=500, detail="Failed to stop VM")
        
        # Revert to snapshot
        logger.info(f"Reverting VM {proxmox_id} to snapshot '{proxmox_snapshot}' for profile {profile_id}")
        if not proxmox_manager.RevertVm(proxmox_id, proxmox_snapshot):
            raise HTTPException(status_code=500, detail="Failed to revert VM to snapshot")
        
        # Start VM
        logger.info(f"Starting VM {proxmox_id} for profile {profile_id}")
        if not proxmox_manager.StartVm(proxmox_id):
            raise HTTPException(status_code=500, detail="Failed to start VM after revert")
        
        logger.info(f"Successfully reverted and restarted VM {proxmox_id} for profile {profile_id} ({db_profile.name})")
        return {"message": f"VM successfully reverted to snapshot '{proxmox_snapshot}' and restarted"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error reverting VM for profile {profile_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error reverting VM: {str(e)}")
