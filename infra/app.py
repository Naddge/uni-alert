#!/usr/bin/env python3
import aws_cdk as cdk

from uni_alert_stack import UniAlertStack

app = cdk.App()
UniAlertStack(app, "UniAlert")
cdk.Tags.of(app).add("project", "unialert")
app.synth()
