from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import subprocess
import json
from typing import List, Dict, Any, Optional
import logging

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="K8s Dashboard Backend")

# Request model for internal test endpoint
class InternalTestRequest(BaseModel):
    url: str

# Test pod configuration
TEST_POD_NAME = "internal-connectivity-test-pod"
TEST_NAMESPACE = "default"  # change if needed

def run_shell(cmd: str, **kwargs) -> str:
    """Execute shell command and return output."""
    try:
        result = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            encoding='utf-8',
            **kwargs
        )
        if result.returncode != 0:
            if result.stdout:
                return result.stdout
            return ''
        return result.stdout
    except Exception as e:
        logger.error(f"Shell command failed: {e}")
        return ''

def parse_pods(json_str: str) -> List[Dict[str, Any]]:
    """Parse Kubernetes pods JSON output."""
    try:
        data = json.loads(json_str)
        pods = []
        for p in data.get('items', []):
            conditions = p.get('status', {}).get('conditions', [])
            ready_cond = next((c for c in conditions if c.get('type') == 'Ready'), {})
            pods.append({
                'name': p['metadata']['name'],
                'namespace': p['metadata']['namespace'],
                'status': p['status'].get('phase', 'Unknown'),
                'ready': ready_cond.get('status', 'False')
            })
        return pods
    except Exception as e:
        logger.error(f"Failed to parse pods JSON: {e}")
        return []

def get_component_status(pods: List[Dict[str, Any]]) -> str:
    """Determine component health status based on pods."""
    if len(pods) == 0:
        return 'Unknown'
    return 'Healthy' if all(p.get('ready') == 'True' for p in pods) else 'Unhealthy'

def get_tigera_statuses() -> List[Dict[str, Any]]:
    """Get Tigera component statuses."""
    output = run_shell('kubectl get tigerastatus -o json')
    try:
        data = json.loads(output)
        statuses = []
        for item in data.get('items', []):
            conditions = item.get('status', {}).get('conditions', [])
            available = next(
                (c for c in conditions if c.get('type') == 'Available'),
                {'status': 'Unknown'}
            )
            statuses.append({
                'name': item['metadata']['name'],
                'available': available,
                'conditions': conditions
            })
        return statuses
    except Exception as e:
        logger.error(f"Failed to get Tigera statuses: {e}")
        return []

def get_ingresses() -> List[Dict[str, Any]]:
    """Get all ingresses from the cluster."""
    ing_str = run_shell('kubectl get ingress --all-namespaces -o json')
    try:
        data = json.loads(ing_str)
        ingress_list = []
        for ing in data.get('items', []):
            namespace = ing['metadata']['namespace']
            name = ing['metadata']['name']
            urls = []
            rules = ing.get('spec', {}).get('rules', [])
            for rule in rules:
                if rule.get('host'):
                    urls.append(f"https://{rule['host']}")
            ingress_list.append({
                'namespace': namespace,
                'name': name,
                'urls': urls
            })
        return ingress_list
    except Exception as e:
        logger.error(f"Failed to parse ingress JSON: {e}")
        return []

def check_ingress_status(ingress_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Check the HTTP status of each ingress URL."""
    for ing in ingress_list:
        ing['statuses'] = []
        for url in ing.get('urls', []):
            try:
                curl_cmd = f'curl -k -s -o /dev/null -w "%{{http_code}}" --max-time 10 "{url}"'
                status = run_shell(curl_cmd).strip()
                ing['statuses'].append({
                    'url': url,
                    'status': status or 'No Response'
                })
            except Exception as e:
                logger.error(f"Curl failed for {url}: {e}")
                ing['statuses'].append({
                    'url': url,
                    'status': 'Curl Failed'
                })
    return ingress_list

def launch_test_pod(target_url: str) -> Dict[str, Any]:
    """Launch a test pod to check internal connectivity."""
    pod_yaml = f"""
apiVersion: v1
kind: Pod
metadata:
  name: {TEST_POD_NAME}
  namespace: {TEST_NAMESPACE}
spec:
  restartPolicy: Never
  containers:
  - name: tester
    image: lqshow/busybox-curl:latest
    command: ['sh', '-c', 'echo "Testing {target_url}..."; curl -v --max-time 50 {target_url}']
"""
    try:
        result = subprocess.run(
            'kubectl apply -f -',
            shell=True,
            input=pod_yaml,
            capture_output=True,
            text=True,
            encoding='utf-8'
        )
        if result.returncode == 0:
            return {'success': True, 'message': result.stdout}
        else:
            return {'success': False, 'error': result.stderr}
    except Exception as e:
        return {'success': False, 'error': str(e)}

def get_test_pod_logs() -> Dict[str, Any]:
    """Get logs from the test pod."""
    try:
        status_json = run_shell(f'kubectl get pod -n {TEST_NAMESPACE} {TEST_POD_NAME} -o json')
        if not status_json:
            return {'success': False, 'error': 'Pod not found'}
        
        status = json.loads(status_json)
        phase = status.get('status', {}).get('phase', '')
        
        if phase not in ['Succeeded', 'Failed']:
            return {'success': True, 'logs': '(Pod still running or pending...)'}
        
        logs = run_shell(f'kubectl logs -n {TEST_NAMESPACE} {TEST_POD_NAME}')
        return {'success': True, 'logs': logs}
    except Exception as e:
        return {'success': False, 'error': str(e)}

def delete_test_pod() -> Dict[str, Any]:
    """Delete the test pod."""
    try:
        run_shell(f'kubectl delete pod -n {TEST_NAMESPACE} {TEST_POD_NAME} --ignore-not-found')
        return {'success': True, 'message': 'Test pod deleted'}
    except Exception as e:
        return {'success': False, 'error': str(e)}

@app.get("/api/summary")
async def get_summary():
    """Get comprehensive Kubernetes cluster health summary."""
    try:
        # Get pods for different components
        calico_pods = parse_pods(
            run_shell('kubectl get pods -A -l k8s-app=calico-node -o json')
        )
        coredns_pods = parse_pods(
            run_shell('kubectl get pods -A -l k8s-app=kube-dns -o json')
        )
        ingress_nginx_pods = parse_pods(
            run_shell('kubectl get pods -n ingress-nginx -o json')
        )
        ingress_nginx_mgmt_pods = parse_pods(
            run_shell('kubectl get pods -n ingress-nginx-mgmt -o json')
        )
        
        # Determine component statuses
        components = {
            'calico': get_component_status(calico_pods),
            'coredns': get_component_status(coredns_pods),
            'ingress-nginx': get_component_status(ingress_nginx_pods),
            'ingress-nginx-mgmt': get_component_status(ingress_nginx_mgmt_pods)
        }
        
        # Get Tigera statuses
        tigera = get_tigera_statuses()
        
        # Get and check ingresses
        ingress = get_ingresses()
        ingress = check_ingress_status(ingress)
        
        return JSONResponse(content={
            'components': components,
            'pods': {
                'calico': calico_pods,
                'coredns': coredns_pods,
                'ingress-nginx': ingress_nginx_pods,
                'ingress-nginx-mgmt': ingress_nginx_mgmt_pods
            },
            'tigera': tigera,
            'ingress': ingress
        })
    except Exception as e:
        logger.error(f"Error in get_summary: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/internal-test")
async def internal_test(request: InternalTestRequest):
    """Launch a test pod to check internal connectivity to a URL."""
    if not request.url:
        raise HTTPException(status_code=400, detail="Missing url in body")
    
    result = launch_test_pod(request.url)
    return JSONResponse(content=result)

@app.get("/api/test-pod-logs")
async def get_test_pod_logs_endpoint():
    """Get logs from the test pod."""
    result = get_test_pod_logs()
    return JSONResponse(content=result)

@app.delete("/api/cleanup-test-pod")
async def cleanup_test_pod():
    """Delete the test pod."""
    result = delete_test_pod()
    return JSONResponse(content=result)

# Health check endpoint
@app.get("/health")
async def health_check():
    """Basic health check endpoint."""
    return {"status": "healthy"}

# Mount static files
#app.mount("/public", StaticFiles(directory="public"), name="public")
app.mount("/", StaticFiles(directory="public", html=True), name="public")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=3000, log_level="info")
