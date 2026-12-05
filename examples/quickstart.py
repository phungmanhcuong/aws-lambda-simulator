import io
import json
import zipfile

import boto3

from lambda_simulator import Simulator

SOURCE = '''
def handler(event, context):
    if event["qty"] <= 0:
        raise ValueError("qty must be positive")
    return {"total": event["qty"] * event["price"], "by": context.function_name + ":" + context.function_version}
'''
package = io.BytesIO()
with zipfile.ZipFile(package, "w") as z:
    z.writestr("orders.py", SOURCE)

with Simulator():                                  # every boto3 Lambda client in the process now runs locally
    lam = boto3.client("lambda", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    lam.create_function(FunctionName="price", Runtime="python3.12", Handler="orders.handler",
                        Role="arn:aws:iam::123456789012:role/lambda-basic", Code={"ZipFile": package.getvalue()})
    version = lam.publish_version(FunctionName="price")["Version"]
    lam.create_alias(FunctionName="price", Name="live", FunctionVersion=version)

    ok = lam.invoke(FunctionName="price:live", Payload=json.dumps({"qty": 3, "price": 4}))
    print(ok["StatusCode"], ok["ExecutedVersion"], json.loads(ok["Payload"].read()))

    bad = lam.invoke(FunctionName="price", Payload=json.dumps({"qty": 0, "price": 4}))
    error = json.loads(bad["Payload"].read())
    print(bad["StatusCode"], bad["FunctionError"], error["errorType"], "-", error["errorMessage"])
    print(error["stackTrace"][0].strip().splitlines()[0])
    try:
        lam.invoke(FunctionName="price:beta", Payload=b"{}")
    except lam.exceptions.ResourceNotFoundException as e:
        print(e.response["Error"]["Message"])
